"""Open jobs, loaded once per page with what Home and the TV board read on every job.

Home and the TV board each walk the open jobs several times (cars here, waiting on the customer, ready for
pickup, flags, next steps). Each walk used to run its own query and then one more query per job for its
lines, invoices, customer and vehicle. load() fetches them once, with those loaded in a handful of queries
however many jobs are open, and the page hands the same list to every part that needs it.

Reads only. Nothing is written or sent from here.
"""
from sqlalchemy.orm import Session, selectinload

from app.models import Invoice, RepairOrder
from app.ro_status_policy import CLOSED_STATUSES

# What the screens read on each open job.
EAGER = (
    selectinload(RepairOrder.customer),
    selectinload(RepairOrder.vehicle),
    selectinload(RepairOrder.assigned_tech),
    selectinload(RepairOrder.line_items),
    selectinload(RepairOrder.invoices).selectinload(Invoice.payments),
)


def load(db: Session) -> list:
    """Every job that isn't closed, newest first. A job with no status counts as open (as job flags count it);
    see with_status() for the lists that leave those out."""
    return (db.query(RepairOrder).options(*EAGER)
            .filter(RepairOrder.status.is_(None) | RepairOrder.status.notin_(CLOSED_STATUSES))
            .order_by(RepairOrder.id.desc()).all())


def with_status(jobs: list) -> list:
    """The open jobs a `status NOT IN (closed)` query returns: SQL leaves out a job whose status is empty."""
    return [ro for ro in jobs if ro.status is not None]
