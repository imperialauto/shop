"""Where a job stands as paperwork, the way ALLDATA Shop Manager labels its documents.

Shop Manager moves one document through Estimate -> Repair Order -> Invoice, so an unapproved quote
never looks like finished work. The dashboard keeps one job record, and this works the same stage out
from what is on it:

- Estimate: nothing on it is approved yet (a quote, or lines waiting on the customer).
- Repair order: at least one line is approved, and there is no invoice yet.
- Invoice: the job has an invoice that isn't void. It is "owed" while money is left on it.
- Closed: the job was closed as not going ahead.

Reads only. Nothing is written or sent from here.
"""

ESTIMATE, REPAIR_ORDER, INVOICE, CLOSED = "estimate", "repair_order", "invoice", "closed"
LABELS = {ESTIMATE: "Estimate", REPAIR_ORDER: "Repair order", INVOICE: "Invoice", CLOSED: "Closed"}
# Work on a car beats a quote for the same car: a repair order or invoice is never hidden by an estimate.
RANK = {CLOSED: 0, ESTIMATE: 1, REPAIR_ORDER: 2, INVOICE: 3}


def live_invoices(ro) -> list:
    return [inv for inv in (getattr(ro, "invoices", None) or []) if inv.status != "void"]


def stage(ro) -> str:
    if (getattr(ro, "status", None) or "") == "cancelled":
        return CLOSED
    if live_invoices(ro):
        return INVOICE
    if any(getattr(li, "approval", None) == "approved" for li in (getattr(ro, "line_items", None) or [])):
        return REPAIR_ORDER
    return ESTIMATE


def is_work(ro) -> bool:
    """A repair order or invoice: approved work, as opposed to a quote."""
    return stage(ro) in (REPAIR_ORDER, INVOICE)


def label(ro) -> str:
    s = stage(ro)
    if s == INVOICE:
        owed = round(sum(inv.balance for inv in live_invoices(ro)), 2)
        return f"Invoice, ${owed:,.2f} owed" if owed > 0 else "Invoice, paid"
    return LABELS[s]
