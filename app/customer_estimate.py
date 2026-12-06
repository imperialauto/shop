"""What a customer's status page shows of their estimate: the work they already approved with its total,
the items waiting for their OK with prices, and the free items. Same money math as the approval page
and the invoice (money_rules): tax on parts not marked no tax."""
from app import approval_options, discount_conditions, money_rules


def summary(ro) -> dict:
    # A shop credit (discount) counts unless declined, even with no recorded yes: the bill and the
    # approval page count it the same way, so all three show one total.
    lines = [li for li in ro.line_items if li.approval in ("approved", "pending")
             or (money_rules.is_shop_credit(li) and li.approval != "declined")]
    # A discount that depends on a job still waiting (its own job, or "if you approve ...") counts with the
    # waiting work, not as approved; one whose jobs were declined counts nowhere (discount_conditions).
    credits = discount_conditions.split(ro, [li for li in lines if money_rules.is_shop_credit(li)
                                             and li.approval != "pending"])
    held = {li.id for li in credits["waiting"] + credits["failed"]}
    approved = [li for li in lines if li.approval != "pending" and li.id not in held]
    pending = [li for li in lines if li.approval == "pending"]
    to_answer = [li for li in pending if not money_rules.no_charge(li)]
    no_charge = [li for li in pending if money_rules.no_charge(li)]
    waiting_credits = credits["waiting"]
    approved_tax = money_rules.tax_on(approved)
    approved_total = round(sum(li.total for li in approved) + approved_tax, 2)
    answer_tax = money_rules.tax_on(to_answer)
    return {
        "approved": approved,
        "approved_tax": approved_tax,
        "approved_total": approved_total,
        "to_answer": to_answer,
        # Money off that comes with the waiting work if the customer approves it.
        "waiting_credits": waiting_credits,
        "to_answer_total": round(sum(li.total for li in to_answer + waiting_credits) + answer_tax, 2),
        "to_answer_tax": answer_tax,
        "no_charge": no_charge,
        "options": approval_options.groups(to_answer),
    }


def waiting_count(ro) -> int:
    """Items the customer still has to approve or decline; $0 lines need no answer."""
    return sum(1 for li in ro.line_items if li.approval == "pending" and not money_rules.no_charge(li))
