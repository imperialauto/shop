"""Shop supplies added to a job automatically, the same rule as ALLDATA Shop Manager.

The owner's rule (Nov 29): 8% of the job's labor, at most $35, and none on a diag-only visit, an oil
change, a battery test or a U-Haul job. It is off until the owner turns it on: the business setting
"shop_supplies_rules" holds {"on": true, "rate": 0.08, "cap": 35}; "cap": null means no cap.

How it behaves:
* The supplies line is a misc line named like "Shop supplies (8% of labor, $35 max)". It follows the
  labor on the job while it is still a draft line (not yet sent to the customer, not marked done,
  no invoice past draft). Once the customer has been asked about it, it never goes up, but it comes
  down when labor on the job is declined, so supplies are never charged on work that isn't done.
* Raising it on one job: edit the amount on the line. It then becomes a plain "Shop supplies" line
  that the rule never touches again. Any line the shop typed with "shop supplies" in it wins the
  same way, so jobs from before the rule keep exactly what they had.
* Removing the line by hand waives supplies on that job for good (kept in the same setting).
* Nothing here contacts a customer.

It runs as a session hook, so every way a line is added, changed or removed (job page, assistant,
canned jobs, the estimate builder) keeps the supplies line right without each path calling it.
"""
import json
import os
import re

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

SETTING = "shop_supplies_rules"
ENV = "SHOP_SUPPLIES_RULES_JSON"
DEFAULT_RATE = 0.08
DEFAULT_CAP = 35.0
MANUAL_NAME = "Shop supplies"
AUTO_RE = re.compile(r"^Shop supplies \(\d+(?:\.\d+)? ?% of labor", re.I)
MANUAL_RE = re.compile(r"shop\s*suppl", re.I)
LOCKED_STATUSES = {"complete", "delivered", "cancelled"}

# A job made only of these gets no supplies (diag-only visits, oil changes, battery tests).
SKIP_WORDS = re.compile(
    r"diag|inspection fee|oil\s*(?:change|&\s*filter|and\s*filter|service)|lube|battery\s*test|test\s*battery",
    re.I,
)
UHAUL_RE = re.compile(r"u[\s-]?haul", re.I)


def _setting_text(session=None) -> str | None:
    """In a flush, read through that session (a primary-key lookup) so nothing else touches the
    connection mid-save; elsewhere, through the settings cache."""
    from app import business_settings
    if session is None:
        try:
            return business_settings.raw(SETTING)
        except Exception:
            return None
    try:
        with session.no_autoflush:
            row = session.get(business_settings.BusinessSetting, SETTING)
    except Exception:
        row = None
    return row.value if row is not None else os.environ.get(ENV)


def rules(session=None) -> dict:
    """{"on", "rate", "cap", "waived"}; off when unset or unreadable."""
    try:
        data = json.loads(_setting_text(session) or "{}")
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    try:
        rate = float(data.get("rate", DEFAULT_RATE))
        # "cap": null means no most-per-job amount (owner, Nov 29: 8% of labor with no cap).
        cap = None if "cap" in data and data["cap"] is None else float(data.get("cap", DEFAULT_CAP))
    except (TypeError, ValueError):
        rate, cap = DEFAULT_RATE, DEFAULT_CAP
    if not (0 < rate <= 0.5) or not (cap is None or 0 <= cap <= 1000):
        rate, cap = DEFAULT_RATE, DEFAULT_CAP
    waived = [int(x) for x in data.get("waived", []) if str(x).isdigit()]
    return {"on": data.get("on") is True, "rate": rate, "cap": cap, "waived": waived}


def auto_name(rate: float, cap: float | None) -> str:
    pct = f"{rate * 100:g}"
    if cap is None:
        return f"Shop supplies ({pct}% of labor)"
    return f"Shop supplies ({pct}% of labor, ${cap:g} max)"


def is_auto(li) -> bool:
    return (li.item_type or "") == "misc" and bool(AUTO_RE.match(li.description or ""))


def is_manual(li) -> bool:
    return not is_auto(li) and bool(MANUAL_RE.search(li.description or ""))


def _is_uhaul(ro) -> bool:
    c = getattr(ro, "customer", None)
    if c is None:
        return False
    text = " ".join(filter(None, [c.fleet_name, c.first_name, c.last_name]))
    return bool(UHAUL_RE.search(text))


def skipped(ro, lines) -> bool:
    """True for U-Haul jobs and jobs made only of diag, oil change or battery test lines."""
    if _is_uhaul(ro):
        return True
    work = [li for li in lines if (li.item_type or "") != "discount" and not is_auto(li)]
    return bool(work) and all(SKIP_WORDS.search(li.description or "") for li in work)


def amount(lines, rate: float, cap: float | None) -> float:
    labor = sum((li.quantity or 0) * (li.unit_price or 0) for li in lines
                if (li.item_type or "") == "labor" and li.approval != "declined")
    value = max(labor, 0) * rate
    return round(value if cap is None else min(value, cap), 2)


def _locked(ro) -> bool:
    if (ro.status or "") in LOCKED_STATUSES:
        return True
    return any(inv.status != "void" and (inv.status != "draft" or getattr(inv, "customer_signed_at", None))
               for inv in (ro.invoices or []))


def _draft(li) -> bool:
    return li.approval is None and not li.completed_at


def _lines(session, ro_id: int):
    from app.models import LineItem
    with session.no_autoflush:
        rows = session.query(LineItem).filter(LineItem.repair_order_id == ro_id).all()
    rows += [o for o in session.new if isinstance(o, LineItem) and o.repair_order_id == ro_id and o not in rows]
    return [li for li in rows if li not in session.deleted]


def sync(session, ro, rule: dict) -> str | None:
    """Brings the job's supplies line in line with the rule. Returns what changed, for tests."""
    from app.models import LineItem
    if ro is None or ro.id is None or ro.id in rule["waived"] or _locked(ro):
        return None
    lines = _lines(session, ro.id)
    if any(is_manual(li) for li in lines):
        return None
    autos = [li for li in lines if is_auto(li)]
    want = 0.0 if skipped(ro, lines) else amount(lines, rule["rate"], rule["cap"])
    if autos:
        li = autos[0]
        if not _draft(li):
            # The customer was already asked about this figure. It never goes up without asking them
            # again, but when they turn labor down it comes down to 8% of the labor actually being done
            # (found Nov 30: declined labor kept its supplies, and a fully declined job still owed them).
            current = round((li.unit_price or 0) * (li.quantity or 1), 2)
            if li.approval == "declined" or want >= current - 0.004:
                return None
            li.quantity, li.unit_price = 1.0, want
            return "lowered"
        if want <= 0:
            session.delete(li)
            return "removed"
        name = auto_name(rule["rate"], rule["cap"])
        if abs((li.unit_price or 0) * (li.quantity or 1) - want) > 0.004 or li.description != name:
            li.quantity, li.unit_price, li.description = 1.0, want, name
            return "updated"
        return None
    if want <= 0:
        return None
    session.add(LineItem(repair_order_id=ro.id, description=auto_name(rule["rate"], rule["cap"]),
                         item_type="misc", quantity=1.0, unit_price=want, taxable=False))
    return "added"


def _waive(session, ro_ids) -> None:
    from app.business_settings import BusinessSetting
    with session.no_autoflush:
        row = session.get(BusinessSetting, SETTING)
    if row is None:
        return
    try:
        data = json.loads(row.value or "{}")
    except ValueError:
        return
    waived = sorted({*data.get("waived", []), *ro_ids})[-500:]
    data["waived"] = waived
    row.value = json.dumps(data, sort_keys=True)


def _before_flush(session, flush_context, instances) -> None:
    from app.models import LineItem, RepairOrder
    touched = [o for o in (*session.new, *session.dirty, *session.deleted) if isinstance(o, LineItem)]
    if not touched:
        return
    rule = rules(session)
    if not rule["on"]:
        return
    ro_ids, waive = set(), set()
    for li in touched:
        if li.repair_order_id is None:
            with session.no_autoflush:
                parent = li.repair_order
            if parent is not None and parent.id is not None:
                li.repair_order_id = parent.id
        if li.repair_order_id is None:
            continue
        if is_auto(li):
            if li in session.deleted:
                waive.add(li.repair_order_id)  # removed by hand: no supplies on this job
                continue
            if li not in session.new and inspect(li).attrs.unit_price.history.has_changes():
                li.description = MANUAL_NAME  # amount typed by hand: the shop's own line now
            continue
        ro_ids.add(li.repair_order_id)
    if waive:
        _waive(session, waive)
        rule["waived"] = [*rule["waived"], *waive]
    with session.no_autoflush:  # lazy loads here must not start a second flush
        for ro_id in ro_ids - waive:
            sync(session, session.get(RepairOrder, ro_id), rule)


def register() -> None:
    if not event.contains(Session, "before_flush", _before_flush):
        event.listen(Session, "before_flush", _before_flush)
