"""Claude's suggestions for the owner: one list of improvement ideas waiting on his Approve or Pass.

Claude adds an idea through the assistant connector (add_suggestion) whenever it spots one that
isn't already being built: a dashboard fix, an automation, a cost cut, an iPhone shortcut. Each
shows on /suggestions with why it helps, rough effort and what prompted it. He taps Approve or
Pass. Approved ones go back to Claude (list_suggestions) to build; passed ones drop out of sight
but are kept, so the same idea is never suggested twice.

Stored as imperial_tasks rows in their own category, like the Questions queue, so no new table is
needed. The live table only allows its own status words (open, in_progress, blocked, done_verified,
cancelled), so each row keeps the list's own stage in its details and a matching table status
(DB_STATUS). Every other to-do list leaves this category out. The stages:

* suggested  waiting on the owner
* approved   he said yes, waiting on Claude to start it
* building   Claude has started it (usually a pull request on a test branch)
* built      finished; his usual okay still decides whether it goes live
* passed     he said no; kept so it isn't suggested again
* withdrawn  Claude took it back (already done some other way, or no longer makes sense)

Nothing here contacts a customer or anyone else, and approving an idea changes nothing by itself.
"""
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy.orm import Session

from app.imperial_task_model import SUGGESTION_CATEGORY, ImperialTask, ImperialTaskAudit

SOURCE = "claude_suggestion"
SUGGESTED = "suggested"
APPROVED = "approved"
BUILDING = "building"
BUILT = "built"
PASSED = "passed"
WITHDRAWN = "withdrawn"
STATUSES = (SUGGESTED, APPROVED, BUILDING, BUILT, PASSED, WITHDRAWN)
ACTIVE = (SUGGESTED, APPROVED, BUILDING)
# The table status each stage is saved under (the table's check constraint allows only these).
DB_STATUS = {
    SUGGESTED: "open",
    APPROVED: "in_progress",
    BUILDING: "in_progress",
    BUILT: "done_verified",
    PASSED: "cancelled",
    WITHDRAWN: "cancelled",
}
_FROM_DB = {"open": SUGGESTED, "in_progress": APPROVED, "blocked": APPROVED, "done_verified": BUILT,
            "cancelled": PASSED}

# Rough effort, in words he'd use. The key is what Claude sends.
EFFORTS = {
    "quick": "Quick (under an hour)",
    "small": "Small (a few hours)",
    "medium": "Medium (about a day)",
    "big": "Big (several days)",
}
# What it's about, so the page can group and filter.
AREAS = {
    "dashboard": "Dashboard",
    "website": "Website",
    "automation": "Automation",
    "money": "Money",
    "costs": "Cost cut",
    "shop": "Shop and jobs",
    "customers": "Customers",
    "iphone": "iPhone shortcut",
    "security": "Safety and security",
}
# What the owner can do from the page, and where each moves the suggestion.
OWNER_MOVES = {
    "approve": ((SUGGESTED, PASSED), APPROVED),
    "pass": ((SUGGESTED, APPROVED), PASSED),
    "bring_back": ((PASSED,), SUGGESTED),
}
# What Claude can do. It can never approve or pass for him.
CLAUDE_MOVES = {
    BUILDING: (APPROVED,),
    BUILT: (APPROVED, BUILDING),
    WITHDRAWN: (SUGGESTED,),
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _clean(text: str | None, limit: int) -> str:
    return " ".join((text or "").split())[:limit]


def fingerprint(title: str) -> str:
    """The same idea in slightly different words still matches: case, punctuation and spacing ignored."""
    words = re.sub(r"[^a-z0-9 ]+", " ", (title or "").lower()).split()
    return hashlib.sha256(" ".join(words).encode()).hexdigest()[:40]


def info(task: ImperialTask) -> dict:
    try:
        data = json.loads(task.details or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def stage(task: ImperialTask) -> str:
    """The suggestion's stage (suggested, approved, ...), kept in its details."""
    value = info(task).get("stage")
    return value if value in STATUSES else _FROM_DB.get(task.status, SUGGESTED)


def _set_stage(task: ImperialTask, data: dict, value: str) -> None:
    data["stage"] = value
    task.status = DB_STATUS[value]


def _save(task: ImperialTask, data: dict) -> None:
    task.details = json.dumps(data)
    task.updated_at = utc_now()


def _audit(db: Session, task: ImperialTask, actor: str, action: str) -> None:
    db.add(ImperialTaskAudit(task_id=task.id, actor=actor[:64], action=action[:32], event_id=uuid4().hex))


def _shop_day(value) -> str | None:
    from app.appointments import PHOENIX

    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    value = _aware(value)
    return value.astimezone(PHOENIX).strftime("%b %-d") if value else None


def to_json(task: ImperialTask) -> dict:
    data = info(task)
    added = _aware(task.created_at)
    return {
        "suggestion_id": task.id,
        "title": data.get("title") or task.title,
        "why": data.get("why") or "",
        "effort": data.get("effort"),
        "effort_label": EFFORTS.get(data.get("effort"), ""),
        "area": data.get("area"),
        "area_label": AREAS.get(data.get("area"), ""),
        "came_from": data.get("came_from"),
        "status": stage(task),
        "added_at": added.isoformat() if added else None,
        "added_label": _shop_day(added),
        "owner_note": data.get("owner_note"),
        "decided_at": data.get("decided_at"),
        "decided_label": _shop_day(data.get("decided_at")),
        "claude_note": data.get("claude_note"),
        "updated_label": _shop_day(task.updated_at),
    }


def _query(db: Session):
    return db.query(ImperialTask).filter(ImperialTask.category == SUGGESTION_CATEGORY)


def by_status(db: Session, *statuses: str, newest_first: bool = False) -> list[ImperialTask]:
    order = (ImperialTask.updated_at.desc(), ImperialTask.id.desc()) if newest_first else (ImperialTask.created_at, ImperialTask.id)
    rows = _query(db).filter(ImperialTask.status.in_({DB_STATUS[s] for s in statuses})).order_by(*order).all()
    return [t for t in rows if stage(t) in statuses]


def waiting_count(db: Session) -> int:
    return len(by_status(db, SUGGESTED))


def counts(db: Session) -> dict:
    out = {status: 0 for status in STATUSES}
    for task in _query(db).all():
        out[stage(task)] += 1
    return out


def find(db: Session, suggestion_id: int, lock: bool = False) -> ImperialTask | None:
    q = _query(db).filter(ImperialTask.id == suggestion_id)
    return (q.with_for_update() if lock else q).first()


def add(db: Session, actor: str, title: str, why: str, effort: str | None = None, area: str | None = None,
        came_from: str | None = None) -> tuple[ImperialTask, bool]:
    """Add an idea. Returns (row, created).

    An idea already on the list (any status, passed included) comes back as it is with created
    False, so a passed idea is never put in front of him again.
    """
    title = _clean(title, 160)
    if len(title) < 6:
        raise ValueError("Give the suggestion a short title, a few words.")
    why = (why or "").strip()[:1200]
    if len(" ".join(why.split())) < 10:
        raise ValueError("Say why it helps in a sentence.")
    if effort is not None and effort not in EFFORTS:
        raise ValueError(f"Effort is one of: {', '.join(EFFORTS)}.")
    if area is not None and area not in AREAS:
        raise ValueError(f"Area is one of: {', '.join(AREAS)}.")
    key = fingerprint(title)
    existing = db.query(ImperialTask).filter(ImperialTask.source == SOURCE, ImperialTask.external_id == key).first()
    if existing is not None:
        return existing, False
    task = ImperialTask(title=title, source=SOURCE, external_id=key, category=SUGGESTION_CATEGORY,
                        priority="normal")
    data = {"title": title, "why": why, "effort": effort, "area": area,
            "came_from": _clean(came_from, 200) or None, "added_by": actor}
    _set_stage(task, data, SUGGESTED)
    _save(task, data)
    db.add(task)
    db.flush()
    _audit(db, task, actor, "suggestion_added")
    db.commit()
    return task, True


def decide(db: Session, suggestion_id: int, move: str, actor: str, note: str | None = None) -> ImperialTask:
    """The owner's Approve, Pass or Bring back."""
    if move not in OWNER_MOVES:
        raise ValueError("Approve or pass.")
    task = find(db, suggestion_id, lock=True)
    if task is None:
        raise LookupError("That suggestion isn't on the list.")
    allowed_from, to = OWNER_MOVES[move]
    current = stage(task)
    if current == to:
        return task  # a double tap changes nothing
    if current not in allowed_from:
        raise ValueError("Claude already started or finished that one, so it can't be changed here.")
    data = info(task)
    note = _clean(note, 500)
    if note:
        data["owner_note"] = note
    data["decided_at"] = utc_now().isoformat()
    data["decided_by"] = actor
    _set_stage(task, data, to)
    _save(task, data)
    _audit(db, task, actor, f"suggestion_{move}")
    db.commit()
    return task


def approve_all(db: Session, ids: list[int], actor: str) -> int:
    """Approve several waiting suggestions in one tap. Returns how many moved."""
    moved = 0
    for task in _query(db).filter(ImperialTask.id.in_(ids)).all():
        if stage(task) != SUGGESTED:
            continue
        data = info(task)
        data["decided_at"] = utc_now().isoformat()
        data["decided_by"] = actor
        _set_stage(task, data, APPROVED)
        _save(task, data)
        _audit(db, task, actor, "suggestion_approve")
        moved += 1
    db.commit()
    return moved


def claude_update(db: Session, task: ImperialTask, status: str, actor: str, note: str | None = None) -> bool:
    """Claude marks an approved idea started or built, or takes back one he hasn't decided on."""
    if status not in CLAUDE_MOVES:
        raise ValueError("Status is building, built or withdrawn.")
    data = info(task)
    note = _clean(note, 500)
    current = stage(task)
    if current == status:
        if note and note != data.get("claude_note"):
            data["claude_note"] = note
            _save(task, data)
            db.commit()
            return True
        return False
    if current not in CLAUDE_MOVES[status]:
        if status == WITHDRAWN:
            raise ValueError("Only a suggestion still waiting on him can be taken back.")
        raise ValueError("Only a suggestion he approved can be started or marked built.")
    if note:
        data["claude_note"] = note
    _set_stage(task, data, status)
    _save(task, data)
    _audit(db, task, actor, f"suggestion_{status}")
    db.commit()
    return True


def page_groups(db: Session, recent_days: int = 30) -> dict:
    since = utc_now() - timedelta(days=recent_days)
    built = [t for t in by_status(db, BUILT, newest_first=True) if (_aware(t.updated_at) or since) >= since]
    return {
        "waiting": [to_json(t) for t in by_status(db, SUGGESTED)],
        "approved": [to_json(t) for t in by_status(db, APPROVED, BUILDING)],
        "built": [to_json(t) for t in built],
        "passed": [to_json(t) for t in by_status(db, PASSED, newest_first=True)],
    }
