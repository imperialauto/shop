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

Staff (an office or admin login, like Julie) can ask the owner too: staff_ask() queues the same kind
of row with source STAFF_SOURCE and the asker's user id in details. Those show on his Questions page
marked with who asked, "customer waiting" ones first, and ping his phone (app/web_push.py). His answer
goes back to the asker, not to Claude: it pings the asker's phone and shows on their own Questions page
until they tap "Got it, clear" (clear()), and they can take a waiting one back (take_back()).

Nothing here contacts a customer or anyone else.
"""
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy.orm import Session

from app.imperial_task_model import QUESTION_CATEGORY, ImperialTask, ImperialTaskAudit

SOURCE = "claude_question"
STAFF_SOURCE = "staff_question"
URGENT = "urgent"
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


def _commit(db: Session) -> None:
    """Saves, then drops the cached bell numbers so the change shows on the next page, not a minute later."""
    db.commit()
    from app import notifications, owner_inbox
    notifications._count_cache.clear()
    owner_inbox._count_cache.clear()  # the number beside Questions for you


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


def from_staff(task: ImperialTask) -> bool:
    return task.source == STAFF_SOURCE


def first_name(user) -> str:
    name = " ".join((getattr(user, "full_name", None) or "").split()) or (getattr(user, "username", None) or "")
    return name.split(" ")[0][:40] if name else ""


def to_json(task: ImperialTask, now: datetime | None = None) -> dict:
    data = info(task)
    asked = _aware(task.created_at)
    staff = from_staff(task)
    return {
        "from": (data.get("asker_name") or "Staff") if staff else "Claude",
        "from_staff": staff,
        "asker_id": data.get("asker_id") if staff else None,
        "urgent": task.priority == URGENT,
        "link": data.get("link"),
        "cleared": staff and task.status == PICKED_UP,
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
    """Unanswered questions: "customer waiting" ones first, then oldest first, so the one that's
    holding someone up is always on top."""
    rows = _query(db).filter(ImperialTask.status == WAITING).order_by(ImperialTask.created_at, ImperialTask.id).all()
    return sorted(rows, key=lambda t: t.priority != URGENT)  # stable: keeps oldest-first inside each group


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
                    _commit(db)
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
    _commit(db)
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
        who = info(task).get("asker_name") if from_staff(task) else "Claude"
        raise ValueError(f"{who or 'Staff'} already took that question back, so there's nothing to answer.")
    data = info(task)
    if task.status == PICKED_UP and data.get("answer") == reply:
        return task  # a double tap after Claude picked it up changes nothing
    data.update(answer=reply, answered_at=utc_now().isoformat(), answered_by=actor, picked_up_at=None)
    task.status = ANSWERED  # a changed answer goes back to Claude even if it picked up the old one
    _save(task, data)
    _audit(db, task, actor, "question_answered")
    _commit(db)
    if (task.project_key or "").startswith("scan:"):
        from app import scan_reports  # "which job is this scan for?" is acted on right away
        scan_reports.on_answer(db, task, actor)
    return task


def pick_up(db: Session, task: ImperialTask, actor: str) -> bool:
    """Claude has read the answer and acted on it. A staff question's answer is the asker's to clear."""
    if task.status != ANSWERED or from_staff(task):
        return False
    data = info(task)
    data["picked_up_at"] = utc_now().isoformat()
    task.status = PICKED_UP
    _save(task, data)
    _audit(db, task, actor, "answer_picked_up")
    _commit(db)
    return True


def withdraw(db: Session, task: ImperialTask, actor: str, reason: str | None = None) -> bool:
    """Take a question off the queue when it no longer holds (already happened, asked elsewhere)."""
    if task.status != WAITING or from_staff(task):  # a staff question is the asker's to take back
        return False
    data = info(task)
    data["withdrawn_reason"] = _clean(reason, 200) or "No longer needed."
    task.status = WITHDRAWN
    _save(task, data)
    _audit(db, task, actor, "question_withdrawn")
    _commit(db)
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


# ── Staff asking the owner ────────────────────────────────────────────────

def _clean_link(link: str | None) -> str | None:
    """Only a page on this dashboard, like /ro/28 or /customers/5."""
    link = (link or "").strip()[:200]
    if not link.startswith("/") or link.startswith("//") or "\\" in link or any(c.isspace() for c in link):
        return None
    return link


def staff_ask(db: Session, user, question: str, about: str | None = None, link: str | None = None,
              customer_waiting: bool = False) -> tuple[ImperialTask, bool]:
    """A staff login's question for the owner. Returns (row, created).

    The same words from the same person while the first is still waiting return that one (a double tap).
    """
    text = (question or "").strip()
    if len(" ".join(text.split())) < 4:
        raise ValueError("Write the question out in a few words.")
    text = text[:1000]
    about = _clean(about, 120) or None
    for old in _query(db).filter(ImperialTask.status == WAITING, ImperialTask.source == STAFF_SOURCE).all():
        data = info(old)
        if data.get("asker_id") == user.id and \
                " ".join((data.get("question") or "").split()).lower() == " ".join(text.split()).lower():
            if customer_waiting and old.priority != URGENT:
                old.priority = URGENT
                _save(old, data)
                _commit(db)
            return old, False
    actor = f"user:{user.id}"
    task = ImperialTask(title=_clean(text, 200), source=STAFF_SOURCE, external_id=uuid4().hex,
                        category=QUESTION_CATEGORY, priority=URGENT if customer_waiting else "normal", status=WAITING)
    _save(task, {"question": text, "about": about, "options": [], "link": _clean_link(link), "asked_by": actor,
                 "asker_id": user.id, "asker_name": first_name(user) or "Staff"})
    db.add(task)
    db.flush()
    _audit(db, task, actor, "question_asked")
    _commit(db)
    return task, True


def _mine(db: Session, question_id: int, user) -> ImperialTask:
    task = _query(db).filter(ImperialTask.id == question_id, ImperialTask.source == STAFF_SOURCE) \
        .with_for_update().first()
    if task is None or info(task).get("asker_id") != user.id:
        raise LookupError("That question isn't one of yours.")
    return task


def take_back(db: Session, question_id: int, user) -> ImperialTask:
    """The asker takes back a question the owner hasn't answered yet."""
    task = _mine(db, question_id, user)
    if task.status == WITHDRAWN:
        return task
    if task.status != WAITING:
        raise ValueError("He already answered that one, so it can't be taken back.")
    data = info(task)
    data["withdrawn_reason"] = f"Taken back by {data.get('asker_name') or 'staff'}."
    task.status = WITHDRAWN
    _save(task, data)
    _audit(db, task, f"user:{user.id}", "question_withdrawn")
    _commit(db)
    return task


def clear(db: Session, question_id: int, user) -> ImperialTask:
    """The asker has read the owner's answer: it leaves their list."""
    task = _mine(db, question_id, user)
    if task.status == PICKED_UP:
        return task
    if task.status != ANSWERED:
        raise ValueError("That one hasn't been answered yet.")
    data = info(task)
    data["picked_up_at"] = utc_now().isoformat()
    task.status = PICKED_UP
    _save(task, data)
    _audit(db, task, f"user:{user.id}", "answer_picked_up")
    _commit(db)
    return task


def staff_lists(db: Session, user) -> dict:
    """One staff login's own questions: answers to read (newest first) and ones still waiting (oldest first)."""
    rows = [t for t in _query(db).filter(ImperialTask.source == STAFF_SOURCE,
                                         ImperialTask.status.in_((WAITING, ANSWERED))).all()
            if info(t).get("asker_id") == user.id]
    now = utc_now()
    answered = sorted((t for t in rows if t.status == ANSWERED), key=lambda t: _aware(t.updated_at), reverse=True)
    waits = sorted((t for t in rows if t.status == WAITING), key=lambda t: (_aware(t.created_at), t.id))
    return {"answered": [to_json(t, now) for t in answered], "waiting": [to_json(t, now) for t in waits]}


_owner_cache: dict = {}


def owner_first_name() -> str:
    """The owner's first name for "Ask Jae" buttons. Cached five minutes; "the owner" when it can't be read."""
    import time
    hit = _owner_cache.get("name")
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    name = ""
    try:
        from app.database import SessionLocal
        from app.models import User
        with SessionLocal() as db:
            owner = db.query(User).filter(User.role == "owner", User.is_active.isnot(False)).order_by(User.id).first()
            name = first_name(owner) if owner else ""
    except Exception:  # noqa: BLE001 - a label never breaks a page
        name = ""
    name = name or "the owner"
    _owner_cache["name"] = (time.monotonic(), name)
    return name
