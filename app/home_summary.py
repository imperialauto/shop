"""The numbers at the top of the home screen. Each one links to where you act on it."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import calendar_feed, cycle_time
from app.appointment_model import Appointment
from app.appointments import PHOENIX
from app.dispatch_model import DispatchItem
from app.models import Invoice, LineItem, Payment, RepairOrder
from app.ro_status_policy import CLOSED_STATUSES

# Every non-delivered status must be represented. In particular, customer approval
# does not mean work has started, and complete does not prove invoice/payment/pickup.
STAGES = (("intake", "Intake"), ("diagnosing", "Diagnosing"), ("waiting_approval", "Waiting approval"),
          ("approval_received", "Approval received"), ("waiting_parts", "Parts ordered"),
          ("in_progress", "In progress"), ("complete", "Work complete"))


def summary(db: Session, user, now: datetime | None = None) -> dict:
    now = now or datetime.now(PHOENIX)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        needs_you = db.query(DispatchItem).filter(DispatchItem.status == "needs_owner").count()
        urgent = db.query(DispatchItem).filter(DispatchItem.status == "needs_owner", DispatchItem.urgency != "normal").count()
        booked = db.query(Appointment).filter(Appointment.status.in_(("tentative", "confirmed")),
                                              Appointment.starts_at >= start.astimezone(timezone.utc),
                                              Appointment.starts_at < (start + timedelta(days=1)).astimezone(timezone.utc)).count()
        counts = dict(db.query(RepairOrder.status, func.count()).filter(RepairOrder.status.notin_(CLOSED_STATUSES)).group_by(RepairOrder.status).all())
        # Waiting on a customer = an open job with a line still waiting on their yes (as Home's list counts it).
        # A job left in waiting_approval with nothing pending, or a closed job, isn't waiting on anyone.
        awaiting = {row[0] for row in db.query(LineItem.repair_order_id).join(RepairOrder).filter(
            LineItem.approval == "pending", RepairOrder.status.notin_(CLOSED_STATUSES)).all()}
        money = None
        if user.role == "owner":
            open_invoices = db.query(Invoice).filter(Invoice.status.in_(("draft", "sent"))).all()
            paid_on = {inv.id: sum(p.amount for p in db.query(Payment).filter(Payment.invoice_id == inv.id).all()) for inv in open_invoices}
            # This week's money in is the Money page's own figure (payments, deposits not on an invoice
            # yet, money marked "Got it"), so the two pages always agree.
            from app.routes.finance import sales_in  # late import: finance pulls in the web routes
            week_start = start.date() - timedelta(days=start.weekday())
            money = {"owed": round(sum(max(inv.total - paid_on[inv.id] - (inv.waived_amount or 0), 0) for inv in open_invoices), 2),
                     "owed_count": len(open_invoices),
                     "paid_week": sales_in(db, week_start, start.date() + timedelta(days=1)),
                     "cycle": cycle_time.recent(db)}
    except SQLAlchemyError:
        db.rollback()
        return {"ready": False}
    events = calendar_feed.upcoming(now, days=1)
    today_events = [e for e in (events or []) if e["start"].astimezone(PHOENIX).date() == now.date()] if events is not None else None
    return {"ready": True, "needs_you": needs_you, "urgent": urgent,
            "today": booked + (len(today_events) if today_events else 0), "calendar_ok": today_events is not None,
            "awaiting": len(awaiting),
            "stages": [{"key": k, "label": label, "count": counts.get(k, 0)} for k, label in STAGES],
            "money": money}
