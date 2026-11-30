"""Live counts of pay-per-use calls, so the Costs page can price them as they happen.

Two kinds of meter:
- Texts are counted from the shop line's message log (communications), which every sent and received
  text is already mirrored into. Nothing new is stored for them.
- AI calls (Groq) are counted here as they are made: record("ai_calls") adds one to this month's row in
  usage_counts. Counting never blocks or breaks the call it counts; if the table isn't there yet, it does nothing.

Months are Phoenix months, the same as the rest of the money pages.
"""
import threading
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from app.appointments import PHOENIX
from app.cost_model import UsageCount
from app.models import Communication

METERS = {
    "texts_out": "Texts sent from the shop line",
    "texts_all": "Texts sent and received on the shop line",
    "ai_calls": "AI replies and drafts (Groq)",
}
COUNTED_HERE = ("ai_calls",)


def month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def _month_utc_bounds(day: date) -> tuple[datetime, datetime]:
    """Start and end of day's Phoenix month as naive UTC, the way communications.created_at is stored."""
    start = datetime(day.year, day.month, 1, tzinfo=PHOENIX)
    end = datetime(day.year + (day.month == 12), 1 if day.month == 12 else day.month + 1, 1, tzinfo=PHOENIX)
    return (start.astimezone(timezone.utc).replace(tzinfo=None), end.astimezone(timezone.utc).replace(tzinfo=None))


def record(meter: str, n: int = 1, session_factory=None) -> bool:
    """Adds n to this month's count for a meter counted here. Returns False when it couldn't (never raises)."""
    if meter not in COUNTED_HERE or n <= 0:
        return False
    if session_factory is None:
        from app.database import SessionLocal as session_factory
    key = month_key(datetime.now(PHOENIX).date())
    try:
        with session_factory() as db:
            row = db.query(UsageCount).filter(UsageCount.meter == meter, UsageCount.month == key).first()
            if row is None:
                db.add(UsageCount(meter=meter, month=key, count=n))
            else:
                row.count = (row.count or 0) + n
                row.updated_at = datetime.now(timezone.utc)
            db.commit()
        return True
    except SQLAlchemyError:
        return False  # table not created yet, or a write race; a missed count is better than a failed reply
    except Exception:  # noqa: BLE001 -- counting must never break the call it counts
        return False


def record_soon(meter: str, n: int = 1) -> None:
    """record() without holding up an async request: the write runs on a short-lived thread."""
    threading.Thread(target=record, args=(meter, n), daemon=True).start()


def counts(db, day: date) -> dict:
    """{meter: count} for day's month. A meter that can't be read is left out, so the page can say so."""
    found = {}
    start, end = _month_utc_bounds(day)
    try:
        base = db.query(func.count(Communication.id)).filter(
            Communication.channel == "sms", Communication.created_at >= start, Communication.created_at < end)
        found["texts_out"] = int(base.filter(Communication.direction == "outbound").scalar() or 0)
        found["texts_all"] = int(base.scalar() or 0)
    except SQLAlchemyError:
        db.rollback()
    try:
        for row in db.query(UsageCount).filter(UsageCount.month == month_key(day)).all():
            found[row.meter] = int(row.count or 0)
        for meter in COUNTED_HERE:
            found.setdefault(meter, 0)
    except SQLAlchemyError:
        db.rollback()
    return found


def days_in_month(day: date) -> int:
    nxt = date(day.year + (day.month == 12), 1 if day.month == 12 else day.month + 1, 1)
    return (nxt - timedelta(days=1)).day
