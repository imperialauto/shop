"""Owner close-out: mark a job done (and picked up) in one step, with no text to the customer.

For jobs where the customer said yes in person or on a call and the work is already finished, so
the normal path (send for approval, approve, start, complete, picked up) doesn't fit. The owner
ticks the lines the customer agreed to; those are recorded as approved in person under the
owner's name. Lines left unticked that were never agreed are marked declined, so they're not
billed. Ticked lines are marked done. The job moves to Complete, or straight to Picked up.

Nothing is texted: the ready-for-pickup text and the review request that the status buttons
start are skipped on purpose, any queued approval text is cancelled, and the website request is
closed. No invoice is made here. Picked up is refused while the job has billable work and no
invoice, so money owed never drops off the owed lists: close out as Complete, invoice, then pick up.
"""
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.dispatch_model import DispatchAudit
from app.models import RepairOrder

SOURCES = ("in_person", "phone")


class CloseOutError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def problem(ro: RepairOrder) -> CloseOutError | None:
    if ro.status == "delivered":
        return CloseOutError(409, "This job is already picked up.")
    if ro.status == "cancelled":
        return CloseOutError(409, "This job was closed as not going ahead. Reopen it first.")
    return None


def close_out(db: Session, ro: RepairOrder, actor: str, approved_ids, picked_up: bool,
              source: str = "in_person", note: str = "") -> dict:
    """Caller commits. Returns what changed. Raises CloseOutError."""
    err = problem(ro)
    if err:
        raise err
    if source not in SOURCES:
        raise CloseOutError(422, "Choose in person or by phone.")
    wanted = {int(i) for i in approved_ids or []}
    lines = {li.id: li for li in ro.line_items}
    unknown = wanted - set(lines)
    if unknown:
        raise CloseOutError(422, "One of the ticked lines isn't on this job any more. Reload and try again.")
    work = [li for li in ro.line_items if li.item_type != "discount"]
    if not any(li.approval == "approved" for li in work) and not wanted:
        raise CloseOutError(422, "Tick at least one item the customer agreed to.")
    invoiced = any(inv.status != "void" for inv in ro.invoices)
    now = datetime.now(timezone.utc)
    who = (actor or "owner")[:64]
    approved, declined, done = [], [], []
    for li in work:
        if li.id in wanted and li.approval != "approved":
            if invoiced:
                raise CloseOutError(409, "This job has an invoice that doesn't include every ticked line. "
                                         "Void it first, or leave those lines unticked.")
            li.approval, li.decided_at = "approved", now
            li.approval_source, li.approval_recorded_by = source, who
            approved.append(li)
        elif li.id not in wanted and li.approval in (None, "pending"):
            li.approval, li.decided_at = "declined", now
            li.approval_source, li.approval_recorded_by = "shop", who
            declined.append(li)
        if li.approval == "approved" and not li.completed_at and hasattr(li, "completed_at"):
            li.completed_at = now
            if hasattr(li, "completed_by"):
                li.completed_by = who
            done.append(li)
    for li in ro.line_items:
        if li.item_type == "discount" and li.approval in (None, "pending"):
            li.approval, li.decided_at, li.approval_source = "approved", now, "shop"
    ro.removed_since_approval = None
    if picked_up:
        from app import money_rules
        owed = money_rules.pickup_error(ro)
        if owed:
            raise CloseOutError(409, owed + " Close it out as Complete, make the invoice, then mark it picked up.")
    before = ro.status
    ro.status = "delivered" if picked_up else "complete"
    from app import approval_links, website_alerts
    approval_links.close_for(db, ro, actor=who, action="job_closed_out")
    website_alerts.close_for_job(db, ro, who, "job closed out by owner")
    detail = (f"Job #{ro.id} {before} -> {ro.status}: {len(approved)} approved {source.replace('_', ' ')}, "
              f"{len(declined)} not agreed. No text sent." + (f" {note.strip()}" if note and note.strip() else ""))
    db.add(DispatchAudit(item_id=None, actor=who, action="job_closed_out", detail=detail[:255]))
    return {"status": ro.status, "previous": before, "approved": [li.id for li in approved],
            "declined": [li.id for li in declined], "marked_done": [li.id for li in done]}


def not_going_ahead(db: Session, ro: RepairOrder, actor: str) -> dict:
    """The job was just closed as not going ahead. Caller sets the status and commits.

    Its visits still to come are cancelled, so they leave the calendar and free the bay, and the
    owner's reminder tasks for its visits are closed. Booking-confirmation texts still waiting for the
    messaging service are skipped, and any queued approval text is closed. Texts already sent (or
    already handed to the messaging service) and past visits are left as they are. Nothing is texted,
    and the website lead is not reopened for follow-up, since the customer isn't going ahead.
    """
    from app import appointment_followup, approval_links, booking_confirmations
    from app.appointment_model import Appointment
    from app.dispatch_model import DispatchOutbound

    now = datetime.now(timezone.utc)
    who = (actor or "owner")[:64]
    visits = db.query(Appointment).filter(Appointment.repair_order_id == ro.id).all()
    cancelled, skipped = [], []
    for visit in visits:
        if visit.status in booking_confirmations.LIVE and booking_confirmations._utc(visit.ends_at) > now:
            visit.status = "cancelled"
            cancelled.append(visit.id)
        if visit.status != "completed":
            appointment_followup.close_reminder(db, visit, who, "cancelled")
        for row in db.query(DispatchOutbound).filter_by(dedupe_key=booking_confirmations.key_for(visit.id),
                                                       kind=booking_confirmations.KIND, status="queued"):
            booking_confirmations._skip(db, row, now, "job closed as not going ahead")
            skipped.append(row.id)
    approval_links.close_for(db, ro, actor=who, action="job_not_going_ahead")
    db.add(DispatchAudit(item_id=None, actor=who, action="job_not_going_ahead",
                         detail=(f"Job #{ro.id}: {len(cancelled)} visit(s) cancelled, "
                                 f"{len(skipped)} booking text(s) held back. No text sent.")[:255]))
    return {"cancelled_visits": cancelled, "skipped_texts": skipped}
