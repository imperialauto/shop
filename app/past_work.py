"""Past work into a vehicle's history: a repair the shop did and was paid for outside a dashboard job.

Jae, Dec 8: Dwight's Tiguan history on his fleet link left out the Dec 4 blower motor ($220, paid through a
QuickBooks link), because it was never a job here. History import is the standing rule (Nov 28): a feature that
needs history gets a way to put that history in. So the assistant (from QuickBooks, a receipt or the owner's
word) can add the visit as a finished, picked-up job dated the day the work was done, with its lines and what
was paid. It then shows like any other visit: on the vehicle's history, the fleet link and the job list.

Every line is recorded as agreed and done on that day by "past work"; the payment is a deposit dated the day it
came in. A job is refused when the vehicle isn't the customer's, the day is in the future or more than a year
back, or the payment is more than the work. Nothing is texted, invoiced or sent to QuickBooks.
"""
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy.orm import Session

PAST_TAG = "Past work (entered for history)"
MAX_DAYS = 365  # payments can be back-dated a year at most (routes/invoices.py), so past work matches


class PastWorkError(ValueError):
    pass


def _noon_utc(day: date) -> datetime:
    from app.appointments import PHOENIX
    return datetime.combine(day, time(12, 0), tzinfo=PHOENIX).astimezone(timezone.utc)


def add(db: Session, customer_id: int, vehicle_id: int, done_on: date, summary: str, lines: list[dict],
        paid: float, method: str, reference: str, by: str, mileage: int | None = None,
        paid_on: date | None = None):
    """Creates the finished job. lines: [{"description", "item_type", "quantity", "unit_price", "taxable"}].
    Returns the RepairOrder. Commits."""
    from app import job_deposits
    from app.models import LineItem, RepairOrder, Vehicle
    import secrets

    vehicle = db.get(Vehicle, vehicle_id)
    if vehicle is None or vehicle.customer_id != customer_id:
        raise PastWorkError("That vehicle isn't this customer's.")
    from app.appointments import PHOENIX
    today = datetime.now(PHOENIX).date()
    if done_on > today:
        raise PastWorkError("The day the work was done can't be in the future.")
    if done_on < today - timedelta(days=MAX_DAYS):
        raise PastWorkError("Only work from the last year.")
    paid_on = paid_on or done_on
    if paid_on < done_on or paid_on > today:
        raise PastWorkError("The payment date must be on or after the work and not in the future.")
    if not lines:
        raise PastWorkError("Send the work as at least one line.")
    if any((ln.get("item_type") or "labor") == "discount" for ln in lines):
        raise PastWorkError("Send the work as it was charged; no discount lines.")
    when = _noon_utc(done_on)
    naive = when.replace(tzinfo=None)
    ro = RepairOrder(customer_id=customer_id, vehicle_id=vehicle_id, status="complete",
                     concern=f"{PAST_TAG}: {summary.strip()}"[:4000], public_token=secrets.token_urlsafe(32),
                     mileage_in=mileage, mileage_out=mileage, created_at=naive, updated_at=naive)
    db.add(ro)
    db.flush()
    for ln in lines:
        db.add(LineItem(repair_order_id=ro.id, description=ln["description"].strip()[:2000],
                        item_type=ln.get("item_type") or "labor", quantity=float(ln.get("quantity") or 1),
                        unit_price=round(float(ln.get("unit_price") or 0), 2), taxable=bool(ln.get("taxable", True)),
                        approval="approved", decided_at=when, approval_source="in_person",
                        approval_recorded_by=by[:64], created_at=naive, completed_at=when, completed_by="past work"))
    db.flush()
    db.refresh(ro)
    total = job_deposits.job_total(ro)
    if paid and round(paid, 2) > round(total, 2):
        db.rollback()
        raise PastWorkError(f"${paid:,.2f} paid is more than the ${total:,.2f} of work.")
    # Saved before the payment, because recording it reads settings in another session.
    db.commit()
    if paid and paid > 0:
        _dep, error = job_deposits.record(db, ro, round(paid, 2), method, reference, paid_on.isoformat(), by=by)
        if error:
            db.rollback()
            for li in list(ro.line_items):
                db.delete(li)
            db.delete(ro)
            db.commit()
            raise PastWorkError(error)
        db.refresh(ro)
    ro.status = "delivered"
    ro.updated_at = naive
    db.commit()
    db.refresh(ro)
    return ro
