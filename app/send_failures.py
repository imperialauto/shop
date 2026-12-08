"""Customer texts that didn't go out, shown on Needs you until someone marks them handled.

A reply the office or the owner sent to a customer can fail at Quo or be skipped (for
example while texting is paused). Those used to show only in the send log. Now each one sits
at the top of Needs you with the customer's name and a button that opens their reply sheet.
Nothing is resent automatically: a person reads the thread and decides.

"Handled" marks are outbound ids kept in business settings, so no new table is needed.
"""
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app import business_settings

SETTING = "send_failures_handled"
LOOKBACK = timedelta(hours=72)  # the same window the Health check uses
KEEP = 300
STATUS = {"failed": "Didn't send", "skipped": "Not sent"}
ROLES = ("owner", "admin", "office")


def _handled(db: Session) -> list[int]:
    try:
        row = db.get(business_settings.BusinessSetting, SETTING)
        data = json.loads(row.value) if row and row.value else []
    except Exception:  # table missing or bad text: nothing counts as handled
        db.rollback()
        return []
    return [int(x) for x in data if str(x).isdigit()] if isinstance(data, list) else []


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def recent(db: Session, now: datetime | None = None) -> list[dict]:
    """Failed or skipped customer replies from the last 72 hours that nobody has marked handled, newest first."""
    from app.dispatch_model import DispatchItem, DispatchOutbound
    now = now or datetime.now(timezone.utc)
    try:
        rows = db.query(DispatchOutbound).filter(
            DispatchOutbound.updated_at >= now - LOOKBACK,
            DispatchOutbound.status.in_(tuple(STATUS)),
            or_(DispatchOutbound.kind == "dashboard_reply",
                and_(DispatchOutbound.kind == "customer", DispatchOutbound.dedupe_key.like("reply:%"))),
        ).order_by(DispatchOutbound.id.desc()).limit(50).all()
        done = set(_handled(db))
        rows = [r for r in rows if r.id not in done]
        ids = [r.item_id for r in rows if r.item_id]
        items = {i.id: i for i in db.query(DispatchItem).filter(DispatchItem.id.in_(ids)).all()} if ids else {}
    except Exception:
        db.rollback()
        return []
    out = []
    for r in rows:
        item = items.get(r.item_id)
        name = ((item.contact_name or "").strip() if item is not None else "") or "a customer"
        out.append({"id": r.id, "item_id": r.item_id, "name": name, "status": STATUS[r.status],
                    "when": _aware(r.updated_at or r.created_at),
                    "about": " ".join(((item.summary or "") if item is not None else "").split())[:90],
                    "link": f"/dashboard/inbox?reply={r.item_id}" if r.item_id else "/dashboard/inbox"})
    return out


def mark_handled(db: Session, outbound_id: int, actor: str) -> None:
    done = _handled(db)
    if outbound_id not in done:
        done.append(outbound_id)
        business_settings.save(db, SETTING, done[-KEEP:], actor)
        db.commit()
        business_settings.clear_cache()
