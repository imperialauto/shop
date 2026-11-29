"""Questions for the owner: one queue of everything Claude is waiting on him to answer.

Claude asks through the assistant connector (ask_owner_question). Each question shows on
Home and on /questions, oldest first, with tap-to-answer buttons and a box for his own words.
His answer goes straight back to Claude (list_owner_questions), and Claude marks it picked up
once it has acted on it, so nothing sits unanswered or unread without showing.

Stored as imperial_tasks rows in their own category, so no new table is needed and they stay
off the other to-do lists. Status on the row:

* open         waiting on the owner
* in_progress  answered, waiting on Claude to pick the answer up
* done_verified answered and picked up
* cancelled    withdrawn by Claude, or replaced by a newer question on the same task

Nothing here contacts a customer or anyone else.
"""
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy.orm import Session

from app.imperial_task_model import QUESTION_CATEGORY, ImperialTask, ImperialTaskAudit

SOURCE = "claude_question"
WAITING = "open"
ANSWERED = "in_progress"
PICKED_UP = "done_verified"
WITHDRAWN = "cancelled"
MAX_OPTIONS = 4
MAX_LOOKBACK = timedelta(days=14)
STATUS_NAMES = {WAITING: "waiting_on_owner", ANSWERED: "answered", PICKED_UP: "picked_up", WITHDRAWN: "withdrawn"}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _clean(text: str | None, limit: int) -> str:
    return " ".join((text or "").split())[:limit]


def info(task: ImperialTask) -> dict:
    try:
        data = json.loads(task.details or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _save(task: ImperialTask, data: dict) -> None:
    task.details = json.dumps(data)
    task.updated_at = utc_now()


def _audit(db: Session, task: ImperialTask, actor: str, action: str) -> None:
    db.add(ImperialTaskAudit(task_id=task.id, actor=actor[:64], action=action[:32], event_id=uuid4().hex))


def age_label(asked: datetime | None, now: datetime | None = None) -> str:
    asked = _aware(asked)
    if asked is None:
        return ""
    minutes = int(((now or utc_now()) - asked).total_seconds() // 60)
    if minutes < 60:
        return "just now" if minutes < 2 else f"{minutes} min ago"
    if minutes < 24 * 60:
        return f"{minutes // 60} h ago"
    days = minutes // (24 * 60)
    return f"{days} day{'s' if days != 1 else ''} ago"


def _shop_label(iso: str | None) -> str | None:
    if not iso:
        return None
    from app.appointments import PHOENIX
    try:
        moment = _aware(datetime.fromisoformat(iso)).astimezone(PHOENIX)
    except ValueError:
        return None
    return moment.strftime("%b %-d, %-I:%M %p")


def to_json(task: ImperialTask, now: datetime | None = None) -> dict:
    data = info(task)
    asked = _aware(task.created_at)
    return {
        "question_id": task.id,
        "question": data.get("question") or task.title,
        "about": data.get("about"),
        "options": data.get("options") or [],
        "task_key": data.get("task_key"),
        "status": STATUS_NAMES.get(task.status, task.status),
        "asked_at": asked.isoformat() if asked else None,
        "waiting": age_label(asked, now) if task.status == WAITING else None,
        "days_waiting": ((now or utc_now()) - asked).days if asked and task.status == WAITING else None,
        "answer": data.get("answer"),
        "answered_at": data.get("answered_at"),
        "answered_label": _shop_label(data.get("answered_at")),
        "picked_up_at": data.get("picked_up_at"),
        "withdrawn_reason": data.get("withdrawn_reason"),
    }


def _query(db: Session):
    return db.query(ImperialTask).filter(ImperialTask.category == QUESTION_CATEGORY)


def waiting(db: Session) -> list[ImperialTask]:
    """Unanswered questions, oldest first, so the longest-waiting one is always on top."""
    return _query(db).filter(ImperialTask.status == WAITING).order_by(ImperialTask.created_at, ImperialTask.id).all()


def waiting_count(db: Session) -> int:
    return _query(db).filter(ImperialTask.status == WAITING).count()


def recently_answered(db: Session, since: datetime | None = None, limit: int = 20) -> list[ImperialTask]:
    since = _aware(since) or utc_now() - timedelta(days=2)
    return _query(db).filter(ImperialTask.status.in_((ANSWERED, PICKED_UP)),
                             ImperialTask.updated_at >= max(since, utc_now() - MAX_LOOKBACK)) \
        .order_by(ImperialTask.updated_at.desc()).limit(limit).all()


def ask(db: Session, actor: str, question: str, about: str | None = None, options: list[str] | None = None,
        task_key: str | None = None) -> tuple[ImperialTask, bool]:
    """Queue a question. Returns (row, created).

    The same question on the same task again returns the one already waiting. A different
    question on the same task replaces the older one, so only the current ask shows.
    """
    text = (question or "").strip()
    if len(" ".join(text.split())) < 4:
        raise ValueError("Write the question out in a few words.")
    text = text[:1000]
    about = _clean(about, 120) or None
    key = _clean(task_key, 64) or None
    seen, choices = set(), []
    for option in options or []:
        label = _clean(option, 40)
        if label and label.lower() not in seen:
            seen.add(label.lower())
            choices.append(label)
    if len(choices) > MAX_OPTIONS:
        raise ValueError(f"Up to {MAX_OPTIONS} answer buttons.")
    if key:
        for old in _query(db).filter(ImperialTask.status == WAITING, ImperialTask.project_key == key).all():
            data = info(old)
            if " ".join((data.get("question") or "").split()).lower() == " ".join(text.split()).lower():
                if choices and data.get("options") != choices:
                    data["options"] = choices
                    _save(old, data)
                    db.commit()
                return old, False
            old.status = WITHDRAWN
            data["withdrawn_reason"] = "Replaced by a newer question on the same task."
            _save(old, data)
            _audit(db, old, actor, "question_replaced")
    task = ImperialTask(title=_clean(text, 200), source=SOURCE, external_id=uuid4().hex, project_key=key,
                        category=QUESTION_CATEGORY, priority="normal", status=WAITING)
    _save(task, {"question": text, "about": about, "options": choices, "task_key": key, "asked_by": actor})
    db.add(task)
    db.flush()
    _audit(db, task, actor, "question_asked")
    db.commit()
    return task, True


def find(db: Session, question_id: int | None = None, task_key: str | None = None) -> ImperialTask | None:
    if question_id:
        return _query(db).filter(ImperialTask.id == question_id).first()
    if task_key:
        return _query(db).filter(ImperialTask.project_key == " ".join(task_key.split())[:64]) \
            .order_by(ImperialTask.created_at.desc(), ImperialTask.id.desc()).first()
    return None


def answer(db: Session, question_id: int, reply: str, actor: str) -> ImperialTask:
    task = _query(db).filter(ImperialTask.id == question_id).with_for_update().first()
    if task is None:
        raise LookupError("That question isn't in the queue.")
    reply = (reply or "").strip()[:2000]
    if not reply:
        raise ValueError("Tap an answer or type one.")
    if task.status == WITHDRAWN:
        raise ValueError("Claude already took that question back, so there's nothing to answer.")
    data = info(task)
    if task.status == PICKED_UP and data.get("answer") == reply:
        return task  # a double tap after Claude picked it up changes nothing
    data.update(answer=reply, answered_at=utc_now().isoformat(), answered_by=actor, picked_up_at=None)
    task.status = ANSWERED  # a changed answer goes back to Claude even if it picked up the old one
    _save(task, data)
    _audit(db, task, actor, "question_answered")
    db.commit()
    return task


def pick_up(db: Session, task: ImperialTask, actor: str) -> bool:
    """Claude has read the answer and acted on it."""
    if task.status != ANSWERED:
        return False
    data = info(task)
    data["picked_up_at"] = utc_now().isoformat()
    task.status = PICKED_UP
    _save(task, data)
    _audit(db, task, actor, "answer_picked_up")
    db.commit()
    return True


def withdraw(db: Session, task: ImperialTask, actor: str, reason: str | None = None) -> bool:
    """Take a question off the queue when it no longer holds (already happened, asked elsewhere)."""
    if task.status != WAITING:
        return False
    data = info(task)
    data["withdrawn_reason"] = _clean(reason, 200) or "No longer needed."
    task.status = WITHDRAWN
    _save(task, data)
    _audit(db, task, actor, "question_withdrawn")
    db.commit()
    return True


def home_card(db: Session, limit: int = 3) -> dict | None:
    """Home's card: how many are waiting and the oldest few. None when the queue can't be read."""
    try:
        rows = waiting(db)
    except Exception:  # tasks table missing on this database: Home still loads
        db.rollback()
        return None
    now = utc_now()
    return {"count": len(rows), "items": [to_json(t, now) for t in rows[:limit]]}
