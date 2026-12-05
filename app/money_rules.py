"""Shared money rules, so the invoice, the estimate PDF, the approval page, the deposit text and the
owner sheet all agree (code review, Nov 28 2026).

- Tax: 9.2% on parts only, and never on a line whose "no tax" box is ticked (taxable False).
- Unsent lines: on a job where lines were sent to the customer for approval, a line nobody sent
  (approval still None) is not billed until it is sent, or the customer's yes is recorded.
  Jobs where nothing was ever sent (walk-in oil change, counter sale) bill as before.
  Shop discounts and credits always count.
- Options: when an estimate has OPTION 1 / OPTION 2 lines, only one option is ever counted.
  The option the customer approved, or, before they choose, the cheapest one, so a deposit
  never asks for more than the work they could pick.
"""
from app import approval_options

DISCOUNT = "discount"


def tax_rate(shop_id: int | None = None) -> float:
    """Imperial's 9.2%; with shops on, another shop's own rate (app/shop_settings.py)."""
    from app import shop_settings
    return shop_settings.tax_rate(shop_id)


def rate_for(lines) -> float:
    """The tax rate of the shop these lines belong to (a customer's page has no signed-in shop)."""
    lines = list(lines)
    return tax_rate(getattr(lines[0], "shop_id", None) if lines else None)


def is_taxed(li) -> bool:
    return li.item_type == "part" and li.taxable is not False


def taxed_amount(lines) -> float:
    """The part of these lines that sales tax applies to."""
    return round(sum(li.total for li in lines if is_taxed(li)), 2)


def tax_on(lines) -> float:
    lines = list(lines)
    return round(taxed_amount(lines) * rate_for(lines), 2)


def is_shop_credit(li) -> bool:
    """Discounts and credits the shop adds (diag credit, referral, next visit). Never need a yes."""
    return li.item_type == DISCOUNT or (li.total or 0) < 0


def no_charge(li) -> bool:
    """A $0 line the shop lists so the customer sees what was done for free (warranty swap, parts not billed).
    Nothing to approve or decline: the approval page shows it as "No charge" and records it approved."""
    return li.item_type != DISCOUNT and round(li.total or 0, 2) == 0


def unsent(li) -> bool:
    """A line nobody sent to the customer, on a job where other work was sent for approval."""
    if li.approval is not None or is_shop_credit(li):
        return False
    ro = getattr(li, "repair_order", None)
    if ro is None:
        return False
    return any(o.approval is not None for o in ro.line_items if o is not li and not is_shop_credit(o))


def unsent_lines(ro) -> list:
    return [li for li in ro.line_items if unsent(li)]


def option_choice(lines) -> str | None:
    """Which option number counts among these lines: the approved one, else the cheapest. None when
    there aren't two or more options."""
    groups = approval_options.groups(lines)
    if not groups:
        return None
    approved = {approval_options.group_of(li.description) for li in lines if li.approval == "approved"} - {None}
    if len(approved) == 1:
        return approved.pop()
    return min(groups, key=lambda g: (g["total"], int(g["number"])))["number"]


def one_option(lines) -> list:
    """These lines with only one option's lines kept (see option_choice)."""
    lines = list(lines)
    keep = option_choice(lines)
    if keep is None:
        return lines
    return [li for li in lines if approval_options.group_of(li.description) in (None, keep)]


def two_options_approved(lines) -> bool:
    return len({approval_options.group_of(li.description) for li in lines
                if li.approval == "approved"} - {None}) > 1


def invoice_block(ro) -> str | None:
    """A short code for why an invoice can't be made yet: "unsent", "two_options", or None."""
    if unsent_lines(ro):
        return "unsent"
    if two_options_approved(ro.line_items):
        return "two_options"
    return None


def invoice_error(ro) -> str | None:
    """Why an invoice can't be made from this job yet, in words, or None."""
    left = unsent_lines(ro)
    if left:
        names = "; ".join((li.description or "a line")[:40] for li in left[:3])
        more = f" and {len(left) - 3} more" if len(left) > 3 else ""
        return (f"{len(left)} line(s) were added after the estimate went out and the customer hasn't "
                f"approved them: {names}{more}. Send them for approval, record their yes, or remove them.")
    if two_options_approved(ro.line_items):
        return "Two options are approved on this job. Decline the option the customer didn't pick first."
    return None


def billed_work_total(ro) -> float:
    """What the job's billable lines come to, with tax."""
    lines = [li for li in ro.line_items if getattr(li, "billable", False)]
    return round(sum(li.total for li in lines) + tax_on(lines), 2)


def has_live_invoice(ro) -> bool:
    return any(inv.status != "void" for inv in (getattr(ro, "invoices", None) or []))


def pickup_error(ro) -> str | None:
    """A job with billable work can't be marked picked up until it has an invoice, so the money owed
    stays on the Invoices, Money and Home owed lists."""
    if has_live_invoice(ro):
        return None
    total = billed_work_total(ro)
    if total > 0:
        return (f"Make the invoice first. This job has ${total:,.2f} of work and no invoice, so the money "
                "would drop off every owed list.")
    return None


def refund_owed(invoice) -> float:
    """Money taken in beyond the invoice's total (a deposit bigger than the final bill)."""
    return round(max(-(invoice.balance or 0), 0), 2)
