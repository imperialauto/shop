"""The owner's STOP ALL switch. The newest audit row decides, so history is kept."""
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.dispatch_model import OPEN_STATUSES, DispatchAudit, DispatchItem, DispatchOutbound

PAUSED = "sending_paused"
RESUMED = "sending_resumed"
DASHBOARD_REPLY = "dashboard_reply"


def is_paused(db: Session) -> bool:
    row = db.query(DispatchAudit.action).filter(DispatchAudit.action.in_((PAUSED, RESUMED))) \
        .order_by(DispatchAudit.id.desc()).first()
    return bool(row) and row[0] == PAUSED


def _hold_queued(db: Session) -> int:
    """Cancels every text waiting to go out, of any kind. Its item goes back to the owner's list,
    so nothing queued around a STOP ALL is sent later without someone pressing Send again."""
    waiting = db.query(DispatchOutbound).filter(DispatchOutbound.status == "queued").all()
    for row in waiting:
        row.status = "skipped"
        item = db.get(DispatchItem, row.item_id) if row.item_id else None
        if item is None or item.status in OPEN_STATUSES:
            continue
        clash = db.query(DispatchItem.id).filter(DispatchItem.quo_conversation_id == item.quo_conversation_id,
                                                 DispatchItem.status.in_(OPEN_STATUSES),
                                                 DispatchItem.id != item.id).first()
        if clash is None:  # one open item per conversation
            item.status = "needs_owner"
            db.add(DispatchAudit(item_id=item.id, actor="system", action="held_by_stop_all"))
    return len(waiting)


def pause(db: Session, actor: str) -> int:
    """Stops sending. Texts waiting to go out are cancelled, never sent later. Returns how many."""
    held = _hold_queued(db)
    db.add(DispatchAudit(item_id=None, actor=actor, action=PAUSED, detail=f"cancelled {held} queued"))
    db.commit()
    return held


def resume(db: Session, actor: str) -> int:
    """Starts sending again. Anything queued while stopped is held for a fresh Send, so a
    RESUME at night doesn't release a backlog. Returns how many were held."""
    held = _hold_queued(db) if is_paused(db) else 0
    db.add(DispatchAudit(item_id=None, actor=actor, action=RESUMED, detail=f"held {held} queued" if held else None))
    db.commit()
    return held


def sending_allowed() -> bool:
    """For code with no database session. If the switch can't be read, nothing is sent."""
    db = SessionLocal()
    try:
        return not is_paused(db)
    except Exception as err:
        print(f"[SMS BLOCKED] Could not read the stop switch: {type(err).__name__}")
        return False
    finally:
        db.close()
