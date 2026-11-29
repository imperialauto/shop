"""Money owed: finished work that still has a balance, oldest first.

Owner's ask, Nov 28: "list every finished job that still has a balance, with how many days it's been owed
and a one-tap button to text the customer a payment link. Keep unapproved estimates off the list."

Two kinds of row:
- An invoice with money left on it. These get the Text balance button: the balance is a real number.
- Finished work with no invoice yet (marked Complete or Picked up, or every approved line ticked done).
  These show what's left after deposits and a Make invoice button, and no text button, because the amount
  isn't on an invoice yet.

Quotes never show: a job with nothing approved is an estimate, not money owed.

Reading the list changes nothing. queue_text() is only called from the owner's own tap and queues one text.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session, joinedload

from app import approval_links, job_deposits, job_stage, payment_options, ro_status_policy
from app.dispatch_model import DispatchAudit, DispatchItem, DispatchOutbound
from app.models import Invoice, LineItem, RepairOrder

SHOP_TZ = ZoneInfo("America/Phoenix")
CATEGORY = "balance_text"
DASHBOARD_REPLY = "dashboard_reply"
FINISHED = ("complete", "delivered")


def _aware(value) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _days(since, now) -> int | None:
    since = _aware(since)
    return max((now - since).days, 0) if since else None


def _name(ro) -> str:
    c = ro.customer if ro else None
    return " ".join(x for x in ((c.first_name or "").strip(), (c.last_name or "").strip()) if x) if c else ""


def _car(ro) -> str:
    v = ro.vehicle if ro else None
    return " ".join(str(x) for x in (v.year, v.make, v.model) if x) if v else ""


def shop_day(now: datetime) -> str:
    return now.astimezone(SHOP_TZ).date().isoformat()


def conversation_key(invoice_id: int, now: datetime) -> str:
    """One balance text per invoice per shop day, however often the button is pressed."""
    return f"BALANCE{invoice_id}-{shop_day(now)}"


def last_texted(db: Session, invoice_id: int):
    item = (db.query(DispatchItem).filter(DispatchItem.quo_conversation_id.like(f"BALANCE{invoice_id}-%"))
            .order_by(DispatchItem.id.desc()).first())
    return item.created_at if item else None


def _finished(ro) -> bool:
    if ro.status in FINISHED:
        return True
    approved = [li for li in ro.line_items if li.approval == "approved" and (li.unit_price or 0) >= 0
                and li.item_type != "discount"]
    return bool(approved) and all(li.completed_at for li in approved)


def _finished_at(ro):
    done = [li.completed_at for li in ro.line_items if li.completed_at]
    return max(done) if done else ro.updated_at


def _uhaul_settled(db: Session, ro_id: int) -> bool:
    """The U-Haul page shows this job's PO as paid."""
    from app import uhaul
    req = uhaul.for_job(db, ro_id)
    return req is not None and req.status == "paid"


def rows(db: Session, now: datetime | None = None) -> dict:
    from app.routes.invoices import totals_for
    now = now or datetime.now(timezone.utc)
    invoices = (db.query(Invoice)
                .options(joinedload(Invoice.payments),
                         joinedload(Invoice.repair_order).joinedload(RepairOrder.customer),
                         joinedload(Invoice.repair_order).joinedload(RepairOrder.vehicle))
                .filter(Invoice.status != "void").all())
    owed = []
    for inv in invoices:
        if inv.balance <= 0:
            continue
        ro = inv.repair_order
        owed.append({"kind": "invoice", "invoice_id": inv.id, "job_id": inv.repair_order_id, "customer": _name(ro),
                     "vehicle": _car(ro), "total": round(inv.total or 0, 2), "paid": inv.paid_total,
                     "balance": inv.balance, "days": _days(inv.created_at, now),
                     "can_text": approval_links.mobile(ro.customer.phone if ro and ro.customer else None) is not None,
                     "last_texted": last_texted(db, inv.id)})

    invoiced = {inv.repair_order_id for inv in invoices}
    jobs = (db.query(RepairOrder)
            .options(joinedload(RepairOrder.line_items), joinedload(RepairOrder.customer),
                     joinedload(RepairOrder.vehicle), joinedload(RepairOrder.deposits))
            .filter(RepairOrder.status != "cancelled",
                    RepairOrder.id.in_(db.query(LineItem.repair_order_id).filter(LineItem.approval == "approved")))
            .all())
    not_invoiced = []
    for ro in jobs:
        if ro.id in invoiced or not job_stage.is_work(ro) or not _finished(ro):
            continue
        if ro_status_policy.paid_by_uhaul(ro) and _uhaul_settled(db, ro.id):
            continue  # U-Haul billed and paid it through its portal, so nothing is owed here
        total = totals_for([li for li in ro.line_items if li.billable])[3]
        left = round(total - job_deposits.unapplied_total(ro), 2)
        if left <= 0:
            continue
        not_invoiced.append({"kind": "job", "job_id": ro.id, "customer": _name(ro), "vehicle": _car(ro),
                             "total": total, "paid": round(total - left, 2), "balance": left,
                             "days": _days(_finished_at(ro), now), "status": ro.status})

    def oldest_first(row):
        return -(row["days"] if row["days"] is not None else -1)
    owed.sort(key=oldest_first)
    not_invoiced.sort(key=oldest_first)
    return {"invoices": owed, "not_invoiced": not_invoiced,
            "invoiced_total": round(sum(r["balance"] for r in owed), 2),
            "not_invoiced_total": round(sum(r["balance"] for r in not_invoiced), 2),
            "total": round(sum(r["balance"] for r in owed + not_invoiced), 2)}


def message_for(invoice: Invoice) -> str:
    ro = invoice.repair_order
    car = _car(ro) or "vehicle"
    return (f"Hi {approval_links.greeting_for(ro)}, this is Imperial Auto Care. The balance on your {car} is "
            f"${invoice.balance:,.2f}. You can pay by {payment_options.phrase()}. Thank you! Jae")


def queue_text(db: Session, invoice: Invoice, actor: str, now: datetime | None = None, fetch=None) -> tuple[str, str]:
    """The owner tapped Text balance. Queues one text for this invoice today and returns (outcome, note).

    outcome: "queued" (it goes out from the shop line), "held" (waiting in Messages for the owner's Send,
    because the customer's thread couldn't be checked), or "skipped" with why. Never sends twice in a day."""
    from app import customer_file
    from app.config import OWNER_PHONE
    now = now or datetime.now(timezone.utc)
    ro = invoice.repair_order
    if invoice.status == "void" or invoice.balance <= 0:
        return "skipped", "Nothing is owed on this invoice."
    phone = approval_links.mobile(ro.customer.phone if ro and ro.customer else None)
    if phone is None or phone == approval_links.mobile(OWNER_PHONE):
        return "skipped", "There's no customer cell number on file to text."
    from app import sending_pause
    if sending_pause.is_paused(db):
        return "skipped", "Sending is paused (STOP ALL), so nothing was texted."
    key = conversation_key(invoice.id, now)
    if db.query(DispatchItem).filter(DispatchItem.quo_conversation_id == key).first():
        return "skipped", "A balance text for this invoice already went out today."
    try:
        thread, problem = (fetch or customer_file._bridge)("/conversation", phone[-10:])
    except Exception:  # a lookup problem never sends blind: it holds the text instead
        thread, problem = None, "lookup_failed"
    messages = ((thread or {}).get("messages") or []) if problem is None else []
    newest = messages[-1].get("id") if messages else None
    automatic = problem is None and bool(newest)
    stamp = now.astimezone()
    item = DispatchItem(quo_conversation_id=key, customer_phone=phone, customer_id=ro.customer_id,
                        vehicle_id=ro.vehicle_id, category=CATEGORY, urgency="normal",
                        summary=f"Balance text for invoice #{invoice.id} (job #{ro.id}): ${invoice.balance:,.2f} owed.",
                        proposed_action=f"Text {_name(ro) or 'the customer'} the ${invoice.balance:,.2f} balance",
                        draft_reply=message_for(invoice),
                        last_message_id=newest or f"balance:{invoice.id}:{stamp.timestamp():.0f}",
                        thread_message_id=newest, status="approved" if automatic else "needs_owner",
                        created_at=stamp, updated_at=stamp)
    db.add(item)
    db.flush()
    if automatic:
        db.add(DispatchOutbound(dedupe_key=f"balance:{invoice.id}:{item.id}:{newest}"[:160], kind=DASHBOARD_REPLY,
                                item_id=item.id, status="queued"))
    db.add(DispatchAudit(item_id=item.id, actor=(actor or "owner")[:64],
                         action="balance_text_queued" if automatic else "balance_text_held",
                         detail=f"invoice {invoice.id} job {ro.id} ${invoice.balance:,.2f}"[:255]))
    if automatic:
        return "queued", f"Balance text queued to {_name(ro) or 'the customer'} from the shop line."
    return "held", "Couldn't check the customer's texts, so the balance text is waiting in Messages for your Send."
