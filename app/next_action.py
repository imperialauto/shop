"""The one next step for a job, worked out from its own records (R38).

Nothing is stored here: the job's lines, approvals, assignment, invoice and
payments already say where it is, so the answer can never go stale. Each step
names who does it and is either one button (a POST to an existing route) or a
link to the spot on the page where it happens. Customer texts still go through
the owner's YES, and nothing here sends, charges or deletes anything.
"""
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app import tenancy
from app.ro_status_policy import CLOSED_STATUSES
from app.approval_links import conversation_key
from app.dispatch_model import OPEN_STATUSES, DispatchItem, DispatchOutbound
from app.models import RepairOrder

STARTED = ("in_progress", "waiting_parts")


def _since(when) -> str:
    if not when:
        return ""
    when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    hours = (datetime.now(timezone.utc) - when).total_seconds() / 3600
    return f" for {int(hours)} hours" if hours < 48 else f" for {int(hours // 24)} days"


def _first(ro: RepairOrder) -> str:
    from app.approval_links import greeting_for
    name = greeting_for(ro)
    return "the customer" if name == "there" else name


def for_job(db: Session, ro: RepairOrder, role: str) -> dict | None:
    """{"who", "title", "detail", "post"|"href", "button", "fields"} or None when the job is finished."""
    lines = ro.line_items
    invoice = next((i for i in ro.invoices if i.status != "void"), None)
    office = role != "tech"
    sender = role in ("owner", "admin")  # their Ask for approval texts the customer straight away

    if ro.status in ("delivered", "cancelled"):
        return None
    from app import uhaul  # a U-Haul job is billed in U-Haul's portal, not by approval text
    fleet = uhaul.for_job(db, ro.id)
    if fleet is not None:
        return uhaul.job_step(fleet)
    # An invoice may be issued or paid before repair work is finished.
    # Payment alone never means the vehicle is ready to be released.
    if invoice is not None and ro.status == "complete":
        due = invoice.balance
        if due > 0.009:
            return {"who": "Office", "title": f"Collect ${due:,.2f}", "detail": f"Invoice #{invoice.id} is {invoice.status}.",
                    "href": f"/invoices/{invoice.id}", "button": "Record payment"} if office else None
        return {"who": "Office", "title": "Paid in full. Hand over the keys",
                "detail": "Marking it picked up closes the job everywhere.",
                "post": f"/ro/{ro.id}/update-status", "fields": {"status": "delivered"}, "button": "Mark picked up"} if office else None
    if not lines:
        if ro.status == "complete":
            return {"who": "Office", "title": "Review completed job with no charges",
                    "detail": "Confirm whether a diagnostic or service charge is needed, or close out as no-charge.",
                    "href": "#li-description", "button": "Review charges"} if office else None
        return {"who": "Tech or office", "title": "Add the repairs and prices",
                "detail": "Use the line items below, or the estimate tool.", "href": "#li-description", "button": "Add a line"}
    undecided = [li for li in lines if li.approval is None]
    pending = [li for li in lines if li.approval == "pending"]
    approved = [li for li in lines if li.approval == "approved"]
    if ro.status == "complete":
        if not any(li.billable for li in lines):
            return {"who": "Office", "title": "Nothing approved to bill",
                    "detail": "Every line was declined or is still waiting.", "href": "#li-description", "button": "Review lines"} if office else None
        return {"who": "Office", "title": "Work is done. Create the invoice",
                "detail": "Only approved lines are billed, parts taxed at the shop rate.",
                "post": f"/invoices/create/{ro.id}", "fields": {}, "button": "Create invoice"} if office else None
    if undecided and ro.status not in STARTED:
        return {"who": "Office", "title": f"Ask the customer to approve {len(undecided)} item{'s' if len(undecided) != 1 else ''}",
                "detail": (f"Makes {_first(ro)}'s approval link for you to send them yourself. Nothing is texted."
                           if tenancy.other_shop() else
                           f"Texts {_first(ro)} their approval link from the shop line now." if sender
                           else "Queues the approval text for the owner's YES. Nothing goes out on its own."),
                "post": f"/ro/{ro.id}/request-approval", "fields": {}, "button": "Ask for approval"} if office else None
    if pending and (not approved or ro.status not in STARTED):
        link = db.query(DispatchItem).filter(DispatchItem.quo_conversation_id == conversation_key(ro.id),
                                             DispatchItem.status.in_(OPEN_STATUSES + ("approved",))).order_by(
                                                 DispatchItem.id.desc()).first()
        from app.shop_board import approval_sent_at  # late import: shop_board imports this module
        waited = _since(approval_sent_at(db, ro, pending))  # since the link was last sent, as Home counts it
        if link is not None and link.status in OPEN_STATUSES and sender:
            return {"who": "Owner", "title": f"Approval text #{link.id} hasn't gone out yet",
                    "detail": f"Texts {_first(ro)} their approval link now. It won't repeat a link they already have.",
                    "post": f"/ro/{ro.id}/request-approval", "fields": {}, "button": "Text approval link"}
        if link is not None and link.status in OPEN_STATUSES:
            return {"who": "Owner", "title": f"Approval text #{link.id} is waiting for your YES",
                    "detail": f"Reply YES {link.id} to the alert, or send it from the dashboard.", "href": "/dashboard#queue",
                    "button": "Open queue"}
        # An owner YES marks the queue item approved before the Quo send succeeds.
        # Only a successful *customer* outbound result proves the send was recorded.
        sent = (link is not None and db.query(DispatchOutbound).filter(
            DispatchOutbound.item_id == link.id,
            DispatchOutbound.kind.in_(("customer", "dashboard_reply")),
            DispatchOutbound.status == "sent",
        ).first() is not None)
        if sent:
            return {"who": "Customer", "title": f"Waiting on the customer's approval{waited}",
                    "detail": ("The approval text send was recorded. Send a reminder if needed; it won't text them twice before they reply."
                               if sender else "The approval text send was recorded. Queue a reminder if needed."),
                    "post": f"/ro/{ro.id}/request-approval", "fields": {},
                    "button": "Send a reminder" if sender else "Queue a reminder"} if office else None
        return {"who": "Office", "title": "Approval link send is not confirmed",
                "detail": ("No dashboard send is recorded for this job. Sending checks their texts first and won't repeat a link already sent."
                           if sender else "No successful customer text send is recorded for this job. Check Quo; queue a new link if needed. Nothing sends without approval."),
                "post": f"/ro/{ro.id}/request-approval", "fields": {},
                "button": "Text approval link" if sender else "Queue approval link"} if office else None
    if ro.status not in STARTED:
        if not approved:
            return {"who": "Office", "title": "Review declined work",
                    "detail": "The customer declined all quoted work.",
                    "href": "#li-description", "button": "Review lines"} if office else None
        if ro.assigned_tech_id is None and office:
            return {"who": "Office", "title": "Approved. Assign a tech", "detail": f"{len(approved)} approved item{'s' if len(approved) != 1 else ''}.",
                    "href": "#assign-tech", "button": "Choose tech"}
        return {"who": "Tech", "title": "Approved. Start the work", "detail": "Starting it shows on My day, Home and the board.",
                "post": f"/ro/{ro.id}/update-status", "fields": {"status": "in_progress"}, "button": "Start work"}
    if ro.status == "waiting_parts":
        return {"who": "Tech", "title": "Parts ordered", "detail": "When they arrive, carry on.",
                "post": f"/ro/{ro.id}/update-status", "fields": {"status": "in_progress"}, "button": "Parts are here"}
    return {"who": "Tech", "title": "Finish the work", "detail": "Marking it complete tells the office to invoice.",
            "post": f"/ro/{ro.id}/update-status", "fields": {"status": "complete"}, "button": "Mark complete"}


STUCK_AFTER_HOURS = 48
LATE_DAYS = 2  # anything waiting on the shop this long shows red on Home


def days_since(when) -> int:
    """Whole days since a time; naive times are UTC. 0 when unknown."""
    if not when:
        return 0
    when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    return max(int((datetime.now(timezone.utc) - when).total_seconds() // 86400), 0)


def last_activity(ro: RepairOrder):
    """The newest thing that happened on the job: status change, line, decision, invoice or payment."""
    stamps = [ro.updated_at, ro.created_at, ro.signed_at]
    for li in ro.line_items:
        stamps += [li.created_at, li.decided_at]
    for inv in ro.invoices:
        stamps.append(inv.created_at)
        stamps += [p.paid_at for p in inv.payments]
    stamps = [t if t.tzinfo else t.replace(tzinfo=timezone.utc) for t in stamps if t]
    return max(stamps) if stamps else None


def stuck_jobs(db: Session, now: datetime, limit: int = 5) -> list[tuple[RepairOrder, dict, float]]:
    """Open jobs whose next step hasn't moved in two days, oldest first. Read-only."""
    found = []
    for ro in db.query(RepairOrder).filter(RepairOrder.status.notin_(CLOSED_STATUSES)).all():
        step = for_job(db, ro, "owner")
        last = last_activity(ro)
        if step is None or last is None:
            continue
        hours = (now - last).total_seconds() / 3600
        if hours >= STUCK_AFTER_HOURS:
            found.append((ro, step, hours))
    found.sort(key=lambda row: -row[2])
    return found[:limit]


def stuck_text(rows) -> str:
    lines = ["Stuck jobs (no movement in 2+ days):"]
    for ro, step, hours in rows:
        v = ro.vehicle
        car = " ".join(str(x) for x in (v.make, v.model) if x) if v else ""
        who = (ro.customer.first_name or "").strip() if ro.customer else ""
        lines.append(f"#{ro.id} {who}{' ' + car if car else ''}: {step['title']} ({int(hours // 24)}d)")
    lines.append("Each job's page has the one-tap next step.")
    return "\n".join(lines)
