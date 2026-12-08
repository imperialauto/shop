"""Owner task API for Imperial SMS service-to-service calls only.

Feature-flagged and blocked by APP_READ_ONLY. Never sends a customer message.
Caller is the already owner-verified Quo dispatch path on the trusted messaging
service; X-Internal-Key alone must remain secret and least-privileged.
"""
import json
import os
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.next_action import days_since
from app.database import get_db
from app.imperial_task_model import BACKLOG_CATEGORY, BOARD_CATEGORY, PERSONAL_CATEGORY, PROBLEM_CATEGORY, QUESTION_CATEGORY, SHOP_CATEGORY, SUGGESTION_CATEGORY, ImperialTask, ImperialTaskAudit
from app.routes.internal_messaging import require_internal_key

router = APIRouter()


def enabled():
    return os.getenv("IMPERIAL_TASKS_ENABLED", "").strip().lower() == "true"


def require_tasks_enabled():
    if not enabled():
        raise HTTPException(status_code=503, detail="Imperial task storage has not been activated.")
    return True


class CaptureOwnerTask(BaseModel):
    messageId: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=4, max_length=200)
    projectKey: str | None = Field(default=None, pattern="^[a-z0-9-]{1,64}$")
    dueAt: AwareDatetime | None = None
    personal: bool = False


def task_record(task):
    due = task.due_at
    if due is not None and due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return {
        "id": task.id, "title": task.title, "status": task.status,
        "projectKey": task.project_key, "assignedUserId": task.assigned_user_id,
        "priority": task.priority, "dueAt": due.isoformat() if due else None,
    }


@router.post("/capture")
def capture_owner_task(
    payload: CaptureOwnerTask,
    db: Session = Depends(get_db),
    _auth: bool = Depends(require_internal_key),
    _enabled: bool = Depends(require_tasks_enabled),
):
    title = " ".join(payload.title.strip().split())
    if len(title) < 4:
        raise HTTPException(status_code=422, detail="Task requires a meaningful title.")
    # Stable Quo message ID prevents duplicated tasks on webhook retries.
    source, event = "quo_owner", payload.messageId
    existing = db.query(ImperialTask).filter(
        ImperialTask.source == source, ImperialTask.external_id == event,
    ).first()
    if existing:
        return {"recorded": True, "duplicate": True, **task_record(existing)}

    due = payload.dueAt or (datetime.now(timezone.utc) if payload.personal else None)
    task = ImperialTask(source=source, external_id=event, title=title,
                        category=PERSONAL_CATEGORY if payload.personal else "internal",
                        project_key=payload.projectKey, due_at=due.astimezone(timezone.utc) if due else None, status="open")
    try:
        db.add(task)
        db.flush()
        db.add(ImperialTaskAudit(
            task_id=task.id, actor="owner_sms", action="created", event_id=event,
        ))
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.query(ImperialTask).filter(
            ImperialTask.source == source, ImperialTask.external_id == event,
        ).first()
        if existing:
            return {"recorded": True, "duplicate": True, **task_record(existing)}
        raise
    return {"recorded": True, "duplicate": False, **task_record(task)}


def owner_dashboard_tasks(db: Session, role: str) -> dict:
    """Owner-only snapshot for the existing Needs Attention section.

    Missing migration or query errors are NOT reported as an empty task list.
    Disabled means no query against a possibly unmigrated production database.
    """
    if role != "owner" or not enabled():
        return {"enabled": False, "tasks": [], "error": None}
    try:
        rows = db.query(ImperialTask).filter(
            ImperialTask.status.in_(("open", "in_progress", "blocked")),
            ImperialTask.category.notin_((PROBLEM_CATEGORY, BOARD_CATEGORY, QUESTION_CATEGORY, SUGGESTION_CATEGORY)),
        ).order_by(ImperialTask.id.desc()).limit(12).all()
    except Exception:
        # Do not expose database exception detail through the dashboard.
        return {"enabled": True, "tasks": [], "error": "Saved task records could not be loaded."}
    return {"enabled": True, "tasks": [
        {"id": row.id, "title": row.title, "status": row.status,
         "project_key": row.project_key, "priority": row.priority,
         "personal": row.category in (PERSONAL_CATEGORY, BACKLOG_CATEGORY),
         "days_old": days_since(row.created_at)}
        for row in rows
    ], "error": None}


@router.get("/open")
def open_owner_tasks(
    limit: int = 15,
    db: Session = Depends(get_db),
    _auth: bool = Depends(require_internal_key),
    _enabled: bool = Depends(require_tasks_enabled),
):
    if limit < 1 or limit > 25:
        raise HTTPException(status_code=422, detail="Limit must be between 1 and 25.")
    rows = db.query(ImperialTask).filter(
        ImperialTask.status.in_(("open", "in_progress", "blocked")),
        ImperialTask.category.notin_((PROBLEM_CATEGORY, BACKLOG_CATEGORY, QUESTION_CATEGORY, SUGGESTION_CATEGORY)),
    ).order_by(ImperialTask.id.desc()).limit(limit).all()
    return {"tasks": [task_record(task) for task in rows],
            "coverage": "Imperial internal tasks only; Quo and GitHub tasks may be separate."}


class OwnerTaskChange(BaseModel):
    messageId: str = Field(min_length=1, max_length=128)
    operation: Literal["complete", "reopen", "reschedule", "wait", "defer", "personal", "shop", "now"]
    dueAt: AwareDatetime | None = None
    repairOrderId: int | None = Field(None, ge=1)


def change_task(db, task_id, change, actor):
    task = db.query(ImperialTask).filter_by(id=task_id).with_for_update().first()
    if not task:
        raise HTTPException(404, "Imperial task not found.")
    prior = db.query(ImperialTaskAudit).filter_by(
        task_id=task_id, actor=actor, event_id=change.messageId,
    ).first()
    if prior:
        return task_record(task)
    if task.category == QUESTION_CATEGORY:
        raise HTTPException(422, "Answer this on the Questions page.")
    if task.category == SUGGESTION_CATEGORY:
        raise HTTPException(422, "Approve or pass this on the Suggestions page.")
    if task.category == PROBLEM_CATEGORY and change.operation not in ("complete", "reopen"):
        raise HTTPException(422, "Use the Fix list to manage this report.")
    if change.operation in ("defer", "personal", "shop"):
        if change.repairOrderId is not None:
            require_open_order(db, change.repairOrderId)
            task.project_key = f"ro-{change.repairOrderId}"
        task.category = {"defer": BACKLOG_CATEGORY, "personal": PERSONAL_CATEGORY, "shop": SHOP_CATEGORY}[change.operation]
        if change.operation == "personal":
            task.due_at = (change.dueAt or datetime.now(timezone.utc)).astimezone(timezone.utc)
            task.status = "open"
        elif change.operation == "shop":
            task.status = "open"
    elif change.operation == "reschedule":
        if change.dueAt is None:
            raise HTTPException(422, "A date and time are required.")
        task.due_at = change.dueAt.astimezone(timezone.utc)
    elif change.operation == "wait":
        task.status = "blocked"  # shown as "Waiting on them"
    else:
        task.status = "done_verified" if change.operation == "complete" else "open"
        if change.operation == "now":
            task.due_at = None
    task.updated_at = datetime.now(timezone.utc)
    db.add(ImperialTaskAudit(
        task_id=task_id, actor=actor, action=change.operation, event_id=change.messageId,
    ))
    db.commit()
    return task_record(task)


@router.post("/{task_id}/change")
def change_owner_task(
    task_id: int, change: OwnerTaskChange, db: Session = Depends(get_db),
    _auth: bool = Depends(require_internal_key),
    _enabled: bool = Depends(require_tasks_enabled),
):
    return change_task(db, task_id, change, "owner_sms")


def create_dashboard_task(db, owner_id, title, due, *, category=SHOP_CATEGORY, details=None, repair_order_id=None):
    title = " ".join(title.split())
    if not 4 <= len(title) <= 200:
        raise HTTPException(422, "Enter a task title between 4 and 200 characters.")
    event_id = uuid4().hex
    if category == PERSONAL_CATEGORY and due is None:
        due = datetime.now(timezone.utc)
    if repair_order_id is not None:
        require_open_order(db, repair_order_id)
    task = ImperialTask(title=title, source="dashboard", external_id=event_id, category=category,
                        details=(details or "").strip()[:1000] or None,
                        project_key=f"ro-{repair_order_id}" if repair_order_id else None,
                        assigned_user_id=owner_id if category == PERSONAL_CATEGORY else None,
                        due_at=due.astimezone(timezone.utc) if due else None)
    db.add(task)
    db.flush()
    db.add(ImperialTaskAudit(
        task_id=task.id, actor=f"owner:{owner_id}", action="created", event_id=event_id,
    ))
    db.commit()

class OwnerProblemReport(BaseModel):
    messageId: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=3, max_length=4000)
    context: str = Field(default="", max_length=300)


@router.post("/problems")
def save_owner_problem(
    report: OwnerProblemReport,
    db: Session = Depends(get_db),
    _auth: bool = Depends(require_internal_key),
    _enabled: bool = Depends(require_tasks_enabled),
):
    """An app-defect report the owner texted in. Same Fix list as the Report a problem button.
    Returns the saved ID and status so the reply only confirms what was actually stored."""
    task = create_problem_report(db, "owner (text)", report.context or "owner text", report.text,
                                 source="owner_sms_problem", event_id=report.messageId)
    return {"id": task.id, "status": task.status, "title": task.title}


def require_open_order(db, order_id):
    from app.models import RepairOrder

    order = db.get(RepairOrder, order_id)
    if order is None or order.status in ("delivered", "cancelled"):
        raise HTTPException(422, "Enter an open repair order number.")


def _callback(db, phone):
    from app.routes.internal_messaging import _normalize_phone

    key = _normalize_phone(phone)
    return db.query(ImperialTask).filter_by(source="dispatch_callback", external_id=key).with_for_update().first(), key


def record_callback(db, item, message):
    """Keep one callback per caller. A late replay must not reopen a newer decision."""
    task, key = _callback(db, message.phone)
    if len(key) != 10:
        return
    at = (message.callAt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    info = json.loads(task.details) if task and task.details else {}
    latest = datetime.fromisoformat(info["lastCallAt"]) if info.get("lastCallAt") else None
    if latest and at <= latest:
        return
    if task is not None and task.status == "done_verified":
        updated = task.updated_at
        if at <= (updated if updated.tzinfo else updated.replace(tzinfo=timezone.utc)):
            return
        task.category, task.status, task.due_at = PERSONAL_CATEGORY, "open", at
    if task is None:
        task = ImperialTask(source="dispatch_callback", external_id=key, category=PERSONAL_CATEGORY, due_at=at)
        db.add(task)
    label = (item.contact_name or "").strip().rstrip("-").strip()
    task.title = f"Call back {label or message.phone}"[:200]
    task.priority = item.urgency
    note = message.body[:280] or "Missed call."
    if message.callOutcome == "missed" and info.get("note", "").startswith("Voicemail:"):
        note = info["note"]
    task.details = json.dumps({"phone": message.phone, "customerId": item.customer_id,
                               "note": note,
                               "lastCallAt": at.isoformat()})
    task.updated_at = datetime.now(timezone.utc)
    db.flush()
    db.add(ImperialTaskAudit(task_id=task.id, actor="quo_call", action="callback", event_id=message.messageId))


def finish_callback(db, phone, at):
    task, _ = _callback(db, phone)
    if task is None or task.status == "done_verified":
        return
    info = json.loads(task.details or "{}")
    if info.get("lastCallAt") and at > datetime.fromisoformat(info["lastCallAt"]):
        task.status = "done_verified"
        task.updated_at = datetime.now(timezone.utc)
        db.add(ImperialTaskAudit(task_id=task.id, actor="quo_call", action="complete", event_id=f"call:{at.isoformat()}"))


@router.get("/problems")
def list_problem_reports(
    db: Session = Depends(get_db),
    _auth: bool = Depends(require_internal_key),
    _enabled: bool = Depends(require_tasks_enabled),
):
    """For the developers and agents who work the fix list."""
    return {"problems": [{**task_record(task), "details": task.details} for task in problem_reports(db)]}


@router.get("/{task_id}")
def read_owner_task(
    task_id: int, db: Session = Depends(get_db),
    _auth: bool = Depends(require_internal_key),
    _enabled: bool = Depends(require_tasks_enabled),
):
    task = db.get(ImperialTask, task_id)
    if not task:
        raise HTTPException(404, "Imperial task not found.")
    return task_record(task)


class QuoTaskBatch(BaseModel):
    tasks: list[dict] = Field(default_factory=list, max_length=1000)


class QuoTaskAck(BaseModel):
    completed: list[str] = Field(default_factory=list, max_length=200)


@router.post("/quo-sync")
def quo_sync(
    payload: QuoTaskBatch, db: Session = Depends(get_db),
    _auth: bool = Depends(require_internal_key),
    _enabled: bool = Depends(require_tasks_enabled),
):
    """Messaging service posts Quo's task list; gets back tasks to mark done in Quo."""
    from app import quo_task_sync
    return quo_task_sync.sync(db, payload.tasks)


@router.post("/quo-sync/ack")
def quo_sync_ack(
    payload: QuoTaskAck, db: Session = Depends(get_db),
    _auth: bool = Depends(require_internal_key),
    _enabled: bool = Depends(require_tasks_enabled),
):
    from app import quo_task_sync
    return {"acknowledged": quo_task_sync.acknowledge(db, payload.completed)}


# ── App problem reports ("Report a problem" button) ─────────────────────────
# Stored in the existing task table under their own category, so no new
# migration is needed and they never mix into the owner's to-do lists.
PROBLEM_SOURCE = "problem_report"


def create_problem_report(db, user, page: str, comment: str, source: str = PROBLEM_SOURCE,
                          event_id: str | None = None) -> ImperialTask:
    """Saves a Fix list entry. With an event_id (e.g. the owner's Quo message ID) a repeat
    delivery returns the existing entry instead of creating a duplicate."""
    comment = (comment or "").strip()
    if not 3 <= len(comment) <= 4000:
        raise HTTPException(422, "Describe the problem in 3 to 4000 characters.")
    page = (page or "")[:300]
    title = " ".join(comment.split())[:200]
    if event_id:
        existing = db.query(ImperialTask).filter(
            ImperialTask.source == source, ImperialTask.external_id == event_id).first()
        if existing:
            return existing
    event_id = event_id or uuid4().hex
    reporter = getattr(user, "username", None) or getattr(user, "id", None) or str(user)
    task = ImperialTask(
        title=title, source=source, external_id=event_id, category=PROBLEM_CATEGORY,
        project_key="operations",
        details=f"Page: {page}\nReported by: {reporter}\n\n{comment}",
    )
    db.add(task)
    db.flush()
    db.add(ImperialTaskAudit(task_id=task.id, actor=f"user:{getattr(user, 'id', None) or reporter}"[:64], action="reported",
                             event_id=event_id))
    db.commit()
    return task


def reporter_matches(actor: str, user_id, is_owner: bool) -> bool:
    """Whether a Fix list entry's "reported" audit actor is this person. The owner's texted reports count as his."""
    actor = actor or ""
    return actor == f"user:{user_id}" or (is_owner and actor.startswith("user:owner (text)"))


def fixed_for(db, user, days: int = 7) -> list[ImperialTask]:
    """This person's own Fix list reports marked fixed in the last few days, by someone other than them."""
    from datetime import timedelta
    uid, is_owner = getattr(user, "id", None), getattr(user, "role", None) == "owner"
    if uid is None:
        return []
    since = datetime.now(timezone.utc) - timedelta(days=days)
    tasks = db.query(ImperialTask).filter(
        ImperialTask.category == PROBLEM_CATEGORY, ImperialTask.status == "done_verified",
        ImperialTask.updated_at >= since).order_by(ImperialTask.updated_at.desc()).limit(50).all()
    if not tasks:
        return []
    audits = db.query(ImperialTaskAudit).filter(
        ImperialTaskAudit.task_id.in_([t.id for t in tasks]),
        ImperialTaskAudit.action.in_(("reported", "complete"))).order_by(ImperialTaskAudit.id).all()
    reported, completed = {}, {}
    for a in audits:
        (reported if a.action == "reported" else completed)[a.task_id] = a.actor or ""
    mine = []
    for t in tasks:
        if not reporter_matches(reported.get(t.id, ""), uid, is_owner):
            continue
        if completed.get(t.id) in (f"owner:{uid}", f"user:{uid}"):
            continue  # he marked his own report fixed: nothing to tell him
        mine.append(t)
    return mine


def problem_reports(db, include_fixed: bool = False) -> list[ImperialTask]:
    statuses = ("open", "in_progress", "blocked") + (("done_verified",) if include_fixed else ())
    return db.query(ImperialTask).filter(
        ImperialTask.category == PROBLEM_CATEGORY, ImperialTask.status.in_(statuses),
    ).order_by(ImperialTask.id.desc()).limit(200).all()
