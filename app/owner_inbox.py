"""Everything waiting on the owner, gathered for the Questions for you page (/questions).

Claude's own questions live in app/owner_questions.py. This module adds what already waits on
him elsewhere in the dashboard, so the page is never empty while something needs him:

- Suggestions waiting on Approve or Pass (app/suggestions.py)
- Changes waiting on his yes, or changed since he said yes (app/change_review.py)
- Wording waiting for his review on Security & Privacy (app/security_controls.py)
- Customer texts that failed or weren't sent in the last two weeks (also on Needs you)

It also lists what is moving without him ("In progress") and owner to-dos set for a later time
("Pending until a set time"). Each item clears itself once the thing is done where it lives.
Failed texts clear when he taps Mark handled, saved in business settings (no new table).
Reading never changes anything, and nothing here contacts a customer.
"""
import json
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app import business_settings

HANDLED_SETTING = "alerts_handled"
SEND_DAYS = 14  # failed or unsent customer texts older than this drop off the list
KEEP_HANDLED = 400
PENDING_DAYS = 14
MAX_ROWS = 25
COUNT_SECONDS = 60
_count_cache: dict = {}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _age(when: datetime | None, now: datetime) -> str:
    from app.owner_questions import age_label
    return age_label(when, now)


def _shop_time(when: datetime | None) -> str:
    from app.appointments import PHOENIX
    when = _aware(when)
    if when is None:
        return ""
    local = when.astimezone(PHOENIX)
    return local.strftime("%a %b %-d, %-I:%M %p").replace(":00 ", " ")


def _item(key: str, kind: str, title: str, detail: str, link: str, link_label: str,
          when: datetime | None = None, now: datetime | None = None, **extra) -> dict:
    when = _aware(when)
    return {"key": key, "kind": kind, "title": " ".join((title or "").split())[:200],
            "detail": " ".join((detail or "").split())[:240], "link": link, "link_label": link_label,
            "when": when, "age": _age(when, now or utc_now()) if when else "", **extra}


# ---------- failed customer texts ----------

def handled(db: Session) -> dict:
    """{"<send id>": "<when marked>"} read straight from this database session."""
    try:
        row = db.get(business_settings.BusinessSetting, HANDLED_SETTING)
        text = row.value if row else business_settings.raw(HANDLED_SETTING)
        data = json.loads(text or "{}")
    except Exception:  # table missing or bad text: nothing counts as handled
        db.rollback()
        return {}
    data = dict(data) if isinstance(data, dict) else {}
    from app import send_failures
    for sid in send_failures._handled(db):  # marked handled from Needs you counts here too
        data.setdefault(str(sid), "needs-you")
    return data


def mark_handled(db: Session, send_id: int, actor: str) -> bool:
    """Owner looked at a failed or unsent text and dealt with it. Changes no send. Caller commits."""
    from app.dispatch_model import DispatchOutbound
    row = db.get(DispatchOutbound, send_id)
    if row is None or row.status not in ("failed", "skipped"):
        raise LookupError("That text isn't on the failed list.")
    from app import send_failures
    data = handled(db)
    if str(send_id) in data:
        return False
    shared = send_failures._handled(db)  # Needs you keeps its own list; mark it there too so both clear
    if send_id not in shared:
        business_settings.save(db, send_failures.SETTING, (shared + [send_id])[-send_failures.KEEP:], actor[:64])
    data = {k: v for k, v in data.items() if v != "needs-you"}
    data[str(send_id)] = utc_now().isoformat(timespec="seconds")
    if len(data) > KEEP_HANDLED:
        data = dict(sorted(data.items(), key=lambda kv: kv[1])[-KEEP_HANDLED:])
    business_settings.save(db, HANDLED_SETTING, data, actor[:64])
    business_settings.clear_cache()
    _count_cache.clear()
    return True


def failed_sends(db: Session, now: datetime | None = None) -> list[dict]:
    """Customer texts that failed or weren't sent, newest first, leaving out ones marked handled."""
    from app import alert_rules
    from app.dispatch_model import DispatchItem, DispatchOutbound
    from app.routes.alert_center import STATUS, recipient_for
    now = now or utc_now()
    since = now - timedelta(days=SEND_DAYS)
    rows = (db.query(DispatchOutbound).filter(DispatchOutbound.status.in_(("failed", "skipped")))
            .order_by(DispatchOutbound.id.desc()).limit(200).all())
    done = handled(db)
    rows = [r for r in rows if recipient_for(r.kind) == "Customer" and str(r.id) not in done
            and (_aware(r.created_at) or now) >= since][:MAX_ROWS]
    ids = [r.item_id for r in rows if r.item_id]
    items = {i.id: i for i in db.query(DispatchItem).filter(DispatchItem.id.in_(ids)).all()} if ids else {}
    out = []
    for r in rows:
        what = alert_rules.LABELS.get(r.kind, r.kind.replace("_", " "))
        about = " ".join((items[r.item_id].summary if r.item_id in items else "").split())[:90]
        out.append(_item(f"send:{r.id}", "Text not sent", f"{what[:1].upper()}{what[1:]}: {STATUS.get(r.status, r.status).lower()}",
                         about or "Check whether the customer still needs this text.",
                         f"/dashboard/inbox?reply={r.item_id}" if r.item_id else "/dashboard/inbox", "Open the reply", r.created_at, now, send_id=r.id))
    return out


# ---------- other sources ----------

def _suggestions(db: Session, now: datetime, *stages: str) -> list:
    from app import suggestions
    try:
        return suggestions.by_status(db, *stages)
    except Exception:
        db.rollback()
        return []


def suggestion_items(db: Session, now: datetime) -> list[dict]:
    from app import suggestions
    out = []
    for task in _suggestions(db, now, suggestions.SUGGESTED)[:MAX_ROWS]:
        s = suggestions.to_json(task)
        out.append(_item(f"suggestion:{task.id}", "Suggestion", s["title"], s["why"],
                         f"/suggestions#suggestion-{task.id}", "Open in Suggestions", task.created_at, now,
                         suggestion_id=task.id))
    return out


def change_data(fetch: bool) -> dict | None:
    """Open changes from GitHub. fetch=False uses only what's already loaded, so it never waits on GitHub."""
    from app import change_review
    try:
        return change_review.fetch() if fetch else change_review.cached()
    except Exception:
        return None


def change_items(data: dict | None, now: datetime, sections=("ready", "changed")) -> list[dict]:
    from app import change_review
    if not data:
        return []
    saved = change_review.decisions()
    out = []
    for change in data.get("changes") or []:
        decision = saved.get(str(change["number"]))
        section = change_review.section_of(change, decision)
        if section not in sections:
            continue
        detail = {"ready": "Checks passed. Waiting on your yes.",
                  "changed": "Changed since you said yes. Look again.",
                  "approved": "You said yes. Waiting to go live.",
                  "running": "Checks are still running."}[section]
        if section in ("ready", "changed") and change.get("summary"):
            detail = change["summary"]
        out.append(_item(f"change:{change['number']}", "Change", change["title"], detail,
                         f"/changes#change-{change['number']}", "Open in Changes", change.get("updated_at"), now,
                         number=change["number"], sha=change.get("sha") or "", section=section))
    return out


def review_items(now: datetime) -> list[dict]:
    from app import security_controls
    try:
        rows = security_controls.review_status()
    except Exception:
        return []
    out = []
    for row in rows:
        if row["done"]:
            continue
        item = row["item"]
        state = {"missing": "No wording on file yet.", "changed": "Changed since you approved it.",
                 "draft": "Draft, not reviewed."}.get(row["state"], "")
        out.append(_item(f"review:{item.key}", "Review", item.title, f"{state} {item.what}".strip(),
                         "/settings/security-privacy#review", "Read and approve", None, now))
    return out


def waiting(db: Session, now: datetime | None = None, changes: dict | None = None) -> list[dict]:
    """Everything outside Claude's questions that waits on the owner, oldest first within each kind."""
    now = now or utc_now()
    return (suggestion_items(db, now) + change_items(changes, now) + review_items(now)
            + failed_sends(db, now))


def in_progress(db: Session, now: datetime | None = None, changes: dict | None = None) -> list[dict]:
    """What is moving without him: his answers Claude hasn't picked up, approved ideas, approved changes."""
    from app import owner_questions, suggestions
    now = now or utc_now()
    out = []
    try:
        answered = (owner_questions._query(db).filter(owner_questions.ImperialTask.status == owner_questions.ANSWERED)
                    .order_by(owner_questions.ImperialTask.updated_at.desc()).limit(MAX_ROWS).all())
    except Exception:
        db.rollback()
        answered = []
    for task in answered:
        q = owner_questions.to_json(task, now)
        out.append(_item(f"answered:{task.id}", "Your answer", q["question"],
                         f"You said: {q.get('answer') or ''}. "
                         + (f"{q['from']} hasn’t read it yet." if q.get("from_staff") else "Claude is picking it up."),
                         f"/questions#answered-{task.id}", "", task.updated_at, now))
    for task in _suggestions(db, now, suggestions.APPROVED, suggestions.BUILDING)[:MAX_ROWS]:
        s = suggestions.to_json(task)
        stage = "Claude is building it." if s["status"] == suggestions.BUILDING else "You approved it. Claude starts it next."
        out.append(_item(f"suggestion:{task.id}", "Suggestion", s["title"], stage,
                         f"/suggestions#suggestion-{task.id}", "Open in Suggestions", task.updated_at, now))
    out += change_items(changes, now, sections=("approved", "running"))
    return out


def pending(db: Session, now: datetime | None = None) -> list[dict]:
    """Owner and shop to-dos set for a later time (a callback, a follow-up), soonest first."""
    from app.imperial_task_model import PERSONAL_CATEGORY, SHOP_CATEGORY, ImperialTask
    now = now or utc_now()
    try:
        rows = (db.query(ImperialTask)
                .filter(ImperialTask.category.in_((PERSONAL_CATEGORY, SHOP_CATEGORY)),
                        ImperialTask.status.in_(("open", "in_progress", "blocked")),
                        ImperialTask.due_at.isnot(None))
                .order_by(ImperialTask.due_at).limit(100).all())
    except Exception:
        db.rollback()
        return []
    end = now + timedelta(days=PENDING_DAYS)
    out = []
    for task in rows:
        due = _aware(task.due_at)
        if due is None or not (now < due <= end):
            continue
        out.append(_item(f"todo:{task.id}", "To-do", task.title, "", f"/dashboard/tasks?task={task.id}", "Open", None, now,
                         until=_shop_time(due)))
        if len(out) >= MAX_ROWS:
            break
    return out


def count(db: Session) -> int:
    """Claude's questions plus everything else waiting on him. Never waits on GitHub."""
    from app import owner_questions
    try:
        total = owner_questions.waiting_count(db)
    except Exception:
        db.rollback()
        total = 0
    try:
        total += len(waiting(db, changes=change_data(fetch=False)))
    except Exception:
        db.rollback()
    return total


def nav_count(user) -> int:
    """The number beside Questions for you in the menu. Owner only, cached a minute."""
    uid = getattr(user, "id", None)
    if uid is None or getattr(user, "role", None) != "owner":
        return 0
    try:
        from app.routes import imperial_tasks
        if not imperial_tasks.enabled():
            return 0
    except Exception:
        return 0
    hit = _count_cache.get(uid)
    now = time.monotonic()
    if hit and now - hit[0] < COUNT_SECONDS:
        return hit[1]
    n = 0
    try:
        from app.database import SessionLocal
        with SessionLocal() as db:
            n = count(db)
    except Exception:
        n = 0
    _count_cache[uid] = (now, n)
    return n
