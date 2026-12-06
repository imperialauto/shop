"""Server-side guardrails for staff repair-order status changes.

Customer approvals are data, not a dropdown state: staff cannot substitute a
status change for a signed/recorded line decision. The customer-signature and
estimate-approval routes remain independent and keep their existing semantics.

This module has no side effects, database writes, or outbound messaging.
"""
import os

from app.models import RepairOrder


# A job in one of these is finished with: picked up, or closed as not going ahead (a duplicate or a
# quote the customer passed on). Everything else is an open job.
CLOSED_STATUSES = ("delivered", "cancelled")


def is_open(ro) -> bool:
    return (getattr(ro, "status", None) or "intake") not in CLOSED_STATUSES


# Once the work is done (complete), the car is picked up, or the job is closed as not going ahead, its
# estimate lines are settled: nothing is added, edited or taken off from the job page or the assistant.
LINES_LOCKED_STATUSES = ("complete", "delivered", "cancelled")
LINES_LOCKED = ("This job is finished or closed, so its estimate lines can't be added or changed. "
                "If work was missed, move the job back to In progress first.")


def lines_locked(ro) -> bool:
    return (getattr(ro, "status", None) or "intake") in LINES_LOCKED_STATUSES


FINISH_FROM = frozenset(("diagnosing", "approval_received", "in_progress", "waiting_parts", "complete"))


NO_DEPOSIT = "Record the customer's deposit before ordering parts. The owner can override this on the job page."


def has_deposit(ro) -> bool:
    """Money is on file for the job: a deposit that wasn't removed, or a payment on its invoice.
    Records without deposit or invoice lists (older callers' stand-ins) count as having none."""
    if any(getattr(d, "removed_at", None) is None and (getattr(d, "amount", 0) or 0) > 0
           for d in (getattr(ro, "deposits", None) or [])):
        return True
    return any(inv.status != "void" and (getattr(inv, "paid_total", 0) or 0) > 0
               for inv in (getattr(ro, "invoices", None) or []))


def paid_by_uhaul(ro) -> bool:
    """A U-Haul job: U-Haul okays the work on its repair PO and pays through its vendor portal, so there is
    no customer deposit to wait for before ordering parts. Only once the U-Haul page is switched on, so a
    live U-Haul customer's jobs keep the usual approval and deposit rules until then."""
    if os.getenv("UHAUL_ENABLED", "").strip().lower() != "true":
        return False
    customer = getattr(ro, "customer", None)
    return (getattr(customer, "customer_type", None) == "fleet"
            and (getattr(customer, "fleet_name", None) or "").strip().lower().startswith("u-haul"))


def deposit_override_ok(ro: RepairOrder, role: str) -> bool:
    """The owner may move a job with no deposit to Parts ordered on purpose (a fleet account, a customer who
    pays at pickup). Only offered when the missing deposit is the one thing in the way."""
    return (role == "owner" and ro.status != "waiting_parts"
            and status_error(ro, "waiting_parts", role) == (409, NO_DEPOSIT)
            and status_error(ro, "waiting_parts", role, deposit_override=True) is None)


def status_error(ro: RepairOrder, target: str, role: str, deposit_override: bool = False) -> tuple[int, str] | None:
    """Return (HTTP code, user-facing explanation) or None if permitted.

    deposit_override: the owner chose to order parts with no deposit on file. Ignored for anyone else."""
    if target == ro.status:
        return None

    if role == "tech" and target in ("waiting_approval", "approval_received", "delivered"):
        return 403, "Customer approvals and vehicle release are handled by the office."

    if target == "cancelled":
        if role != "owner":
            return 403, "Only the owner can close a job as not going ahead."
        if ro.status == "delivered":
            return 409, "This job was picked up. It can't be closed as not going ahead."
        if any(inv.status != "void" for inv in getattr(ro, "invoices", []) or []):
            return 409, "This job has an invoice. Void it first if the job really isn't going ahead."
        held = round(sum(d.amount or 0 for d in getattr(ro, "deposits", None) or [] if d.removed_at is None), 2)
        if held > 0:
            return 409, (f"This job holds a ${held:,.2f} deposit. Refund it and take it off the job, or move "
                         "it to the job that's going ahead, before closing this one.")
        return None
    if ro.status == "cancelled" and role != "owner":
        return 403, "Only the owner can reopen a job that was closed as not going ahead."
    if ro.status == "delivered" and role != "owner":
        # Moving it back and marking it Complete again would text "ready for pickup" to a
        # customer who already has the car.
        return 403, "Only the owner can reopen a job that was picked up."

    lines = ro.line_items
    # A U-Haul job is okayed on U-Haul's repair PO, not line by line, so its lines count as approved.
    approved = paid_by_uhaul(ro) or any(line.approval == "approved" for line in lines)
    unresolved = any(line.approval in (None, "pending") for line in lines)

    if target == "waiting_approval" and not any(line.approval == "pending" for line in lines):
        return 409, "Use Ask for approval to queue the estimate and record pending lines first."

    if target == "approval_received" and (
        not lines or unresolved or not any(line.approval in ("approved", "declined") for line in lines)
    ):
        return 409, "Record the customer's decision on each quoted line before marking approval received."

    # Diagnosis can begin before a repair estimate exists, but a repair or
    # parts-hold status must have at least one approved item on file.
    if target in ("in_progress", "waiting_parts") and not approved:
        return 409, "Approve at least one quoted repair before starting work or waiting for repair parts."

    # Owner's rule, Nov 28: no parts get ordered until the customer has put money down.
    if (target == "waiting_parts" and not has_deposit(ro) and not paid_by_uhaul(ro)
            and not (deposit_override and role == "owner")):
        return 409, NO_DEPOSIT

    if target == "complete" and unresolved and not approved:
        return 409, "No quoted work has been approved. Resolve the estimate before completing repairs."

    if target == "complete" and ro.status not in FINISH_FROM:
        return 409, "Work must enter diagnosis or repair before it can be marked complete."

    if target == "delivered" and ro.status != "complete":
        return 409, "Mark work complete before recording vehicle delivery."

    if target == "delivered":
        from app import money_rules
        owed = money_rules.pickup_error(ro)
        if owed:
            return 409, owed

    return None


def manual_status_options(ro: RepairOrder, role: str, choices: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Keep the manual status dropdown aligned with the server's guard."""
    return [(key, label) for key, label in choices if status_error(ro, key, role) is None]
