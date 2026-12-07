"""Reminders on the owner's phone when something has waited on him too long (his ask, Dec 7).

Every few minutes the check looks for things still waiting and sends a phone alert (app/web_push.py) the
moment one crosses a reminder mark. Nothing is stored: a reminder goes out when a mark falls between the
last check and this one, so each mark fires once. A restart loses at most one check's window.

What it watches, and when it reminds (time since the thing started waiting):
- a customer text in Needs you with no answer yet: 1 hour and 4 hours (urgent or safety: 15 min and 1 hour)
- a question for the owner (from Claude or the office) still unanswered: 2 hours and 1 day
  (a staff question marked "customer waiting": 30 min and 2 hours)
- a U-Haul roadside offer nobody took: 10 minutes (U-Haul gives it away at about 15);
  a U-Haul repair request not bid: 2 hours and 1 day
- a job whose next step hasn't moved (next_action.stuck_jobs): 2, 4 and 7 days
- an owner to-do (a callback, a fix-it task) past its due time: when it's due and a day later
Quiet hours (10 PM to 7 AM Phoenix) hold reminders, except urgent ones; the first check after 7 AM sends one
summary of everything still waiting instead. More than a few reminders at once become one alert.
Reads only; sends only to the owner's own devices; never contacts a customer.
"""
import logging
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

log = logging.getLogger("uvicorn.error")
PHOENIX = ZoneInfo("America/Phoenix")
CHECK_EVERY = timedelta(minutes=5)
MAX_WINDOW = timedelta(minutes=30)  # after a long pause, don't fire marks from hours ago
QUIET_START, QUIET_END = 22, 7
MAX_SINGLE = 3  # more than this at once become one summary alert
H, M, D = timedelta(hours=1), timedelta(minutes=1), timedelta(days=1)

TEXT_MARKS = (1 * H, 4 * H)
TEXT_URGENT_MARKS = (15 * M, 1 * H)
QUESTION_MARKS = (2 * H, 1 * D)
QUESTION_URGENT_MARKS = (30 * M, 2 * H)
ROADSIDE_MARKS = (10 * M,)
RPO_MARKS = (2 * H, 1 * D)
JOB_MARKS = (2 * D, 4 * D, 7 * D)
TODO_MARKS = (0 * M, 1 * D)

_state = {"last": None, "morning": None}
_lock = threading.Lock()
session_factory = None


def _utc(when):
    if when is None:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _ago(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{hours // 24} days"


def crossed(since, marks, start: datetime, end: datetime) -> bool:
    """True when since + a mark falls in (start, end]."""
    since = _utc(since)
    return since is not None and any(start < since + mark <= end for mark in marks)


def quiet(now: datetime) -> bool:
    hour = now.astimezone(PHOENIX).hour
    return hour >= QUIET_START or hour < QUIET_END


# ── What's waiting ─────────────────────────────────────────────────────────

def waiting(db: Session, now: datetime) -> list[dict]:
    """Everything waiting on the owner right now: {kind, id, since, urgent, title, body, url, marks}."""
    found: list[dict] = []
    for finder in (_texts, _questions, _uhaul, _jobs, _todos):
        try:
            with db.begin_nested():
                found.extend(finder(db, now))
        except Exception:  # noqa: BLE001 - one missing table never stops the rest
            log.warning("idle_alerts_check_failed part=%s", finder.__name__)
    return found


def _texts(db, now):
    from app.dispatch_model import DispatchItem
    from app.web_push import _name
    rows = db.query(DispatchItem).filter(DispatchItem.status == "needs_owner").all()
    out = []
    for item in rows:
        since = _utc(item.updated_at or item.created_at)
        if since is None:
            continue
        urgent = (item.urgency or "normal") != "normal"
        who = _name(db, item.customer_id) or item.contact_name or "A customer"
        out.append({"kind": "text", "id": item.id, "since": since, "urgent": urgent,
                    "title": f"Still waiting on you: {who}",
                    "body": f"{_ago(now - since)} ago · {(item.summary or '').strip()}",
                    "url": f"/dashboard/inbox?reply={item.id}", "marks": TEXT_URGENT_MARKS if urgent else TEXT_MARKS})
    return out


def _questions(db, now):
    from app.imperial_task_model import QUESTION_CATEGORY, ImperialTask
    from app.owner_questions import URGENT, WAITING, info
    out = []
    for task in db.query(ImperialTask).filter(ImperialTask.category == QUESTION_CATEGORY,
                                              ImperialTask.status == WAITING).all():
        since = _utc(task.created_at)
        urgent = task.priority == URGENT
        data = info(task)
        out.append({"kind": "question", "id": task.id, "since": since, "urgent": urgent,
                    "title": "Question still waiting on you" + (f": {data['about']}" if data.get("about") else ""),
                    "body": data.get("question") or task.title, "url": f"/questions#question-{task.id}",
                    "marks": QUESTION_URGENT_MARKS if urgent else QUESTION_MARKS})
    return out


def _uhaul(db, now):
    from app.uhaul import UhaulRequest
    out = []
    for req in db.query(UhaulRequest).filter(UhaulRequest.status == "new").all():
        since = _utc(req.received_at or req.last_seen_at)
        roadside = req.kind == "roadside"
        what = ("U-Haul roadside offer" + (f": {req.customer_name}" if req.customer_name else "") if roadside
                else "U-Haul request not bid yet" + (f": RPO {req.rpo_number}" if req.rpo_number else ""))
        out.append({"kind": "uhaul", "id": req.id, "since": since, "urgent": roadside, "title": what,
                    "body": " · ".join(b for b in (req.year_make, req.location) if b) or (req.subject or ""),
                    "url": f"/uhaul/{req.id}", "marks": ROADSIDE_MARKS if roadside else RPO_MARKS})
    return out


def _jobs(db, now):
    from app import next_action
    out = []
    for ro, step, hours in next_action.stuck_jobs(db, now, limit=50):
        v = ro.vehicle
        car = " ".join(str(x) for x in (v.make, v.model) if x) if v else ""
        who = (ro.customer.first_name or "").strip() if ro.customer else ""
        out.append({"kind": "job", "id": ro.id, "since": now - timedelta(hours=hours), "urgent": False,
                    "title": f"Job #{ro.id} hasn't moved in {int(hours // 24)} days",
                    "body": " · ".join(b for b in (f"{who} {car}".strip(), step.get("title", "")) if b),
                    "url": f"/ro/{ro.id}", "marks": JOB_MARKS})
    return out


def _todos(db, now):
    from app.imperial_task_model import PERSONAL_CATEGORY, ImperialTask
    out = []
    rows = db.query(ImperialTask).filter(ImperialTask.category == PERSONAL_CATEGORY,
                                         ImperialTask.status.in_(("open", "in_progress")),
                                         ImperialTask.due_at.isnot(None)).all()
    for task in rows:
        due = _utc(task.due_at)
        if due > now:
            continue
        out.append({"kind": "todo", "id": task.id, "since": due, "urgent": task.priority == "urgent",
                    "title": f"Overdue: {task.title}", "body": f"Due {_ago(now - due)} ago" if now - due >= M else "Due now",
                    "url": "/my-day", "marks": TODO_MARKS})
    return out


# ── The check ─────────────────────────────────────────────────────────────

def reminders(db: Session, now: datetime, since: datetime) -> list[dict]:
    """What crosses a reminder mark in (since, now], respecting quiet hours."""
    hold = quiet(now)
    return [w for w in waiting(db, now)
            if crossed(w["since"], w["marks"], since, now) and (w["urgent"] or not hold)]


def alerts_for(items: list[dict]) -> list[tuple[dict, str]]:
    from app.web_push import payload
    if not items:
        return []
    if len(items) > MAX_SINGLE:
        body = "; ".join(i["title"] for i in items[:4])
        return [(payload(f"{len(items)} things are waiting on you", body, "/dashboard", "idle-batch"),
                 "high" if any(i["urgent"] for i in items) else "normal")]
    return [(payload(i["title"], i["body"], i["url"], f"idle-{i['kind']}-{i['id']}"), "high" if i["urgent"] else "normal")
            for i in items]


def morning_summary(db: Session, now: datetime) -> list[tuple[dict, str]]:
    from app.web_push import payload
    items = waiting(db, now)
    if not items:
        return []
    counts = {}
    for i in items:
        counts[i["kind"]] = counts.get(i["kind"], 0) + 1
    words = {"text": ("customer text", "customer texts"), "question": ("question", "questions"),
             "uhaul": ("U-Haul request", "U-Haul requests"), "job": ("stuck job", "stuck jobs"),
             "todo": ("overdue to-do", "overdue to-dos")}
    body = ", ".join(f"{n} {words[k][n != 1]}" for k, n in counts.items())
    return [(payload(f"Good morning: {len(items)} things are waiting on you", body, "/dashboard", "idle-morning"),
             "normal")]


def run_check(now: datetime | None = None) -> dict:
    """One check. Returns {"reminders": n, "morning": bool}. Never raises."""
    from app import web_push
    now = now or datetime.now(timezone.utc)
    result = {"reminders": 0, "morning": False}
    try:
        if not web_push.enabled(lookup=True) or not web_push.table_ready():
            return result
        with _lock:
            last = _state["last"] or (now - CHECK_EVERY)
            last = max(last, now - MAX_WINDOW)
            _state["last"] = now
            local = now.astimezone(PHOENIX)
            first_morning = (local.hour == QUIET_END and _state["morning"] != local.date())
            if first_morning:
                _state["morning"] = local.date()
        factory = session_factory or web_push._factory()
        with factory() as db:
            subs = web_push.active_subs(db)
            if not subs:
                return result
            items = reminders(db, now, last)
            alerts = alerts_for(items)
            if first_morning:  # one summary of everything still waiting replaces this check's reminders
                alerts = morning_summary(db, now)
                result["morning"] = True
            for data, urgency in alerts:
                web_push.deliver(db, subs, data, urgency)
            db.commit()
            result["reminders"] = len(items)
            if items or first_morning:
                log.info("idle_alerts sent reminders=%s morning=%s", len(items), first_morning)
    except Exception:  # noqa: BLE001
        log.exception("idle_alerts_run_failed")
    return result
