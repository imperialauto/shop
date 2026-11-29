"""The arithmetic behind the Costs page, kept free of web code so it can be tested on its own.

Everything is converted to a monthly figure so one total covers weekly, monthly, quarterly, yearly and
pay-per-use charges. Business and personal costs are always totalled apart.
"""
import calendar
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import median

from app.cost_model import BILLINGS, COST_CATEGORIES
from app.finance_model import SCOPES
from app.finance_plan import cents, parse_date
from app.usage_meter import METERS, days_in_month

NEW_DAYS = 30            # a cost added this recently is flagged as new
PRICE_CHANGE_SHARE = 0.01  # a last charge this far off the usual amount is flagged
BILLING_WORDS = {
    "weekly": "weekly", "week": "weekly",
    "monthly": "monthly", "month": "monthly", "mo": "monthly",
    "quarterly": "quarterly", "quarter": "quarterly",
    "yearly": "yearly", "annual": "yearly", "annually": "yearly", "year": "yearly", "yr": "yearly",
    "per use": "per_use", "per_use": "per_use", "usage": "per_use", "pay as you go": "per_use",
}
BILLING_LABELS = {"weekly": "Weekly", "monthly": "Monthly", "quarterly": "Every 3 months", "yearly": "Yearly",
                  "per_use": "Pay per use"}


def to_micros(text) -> int:
    """'$0.0079' or '0.01' -> millionths of a dollar. Raises ValueError on anything else."""
    raw = str(text).strip().replace("$", "").replace(",", "")
    if not re.fullmatch(r"\d+(\.\d{1,6})?", raw):
        raise ValueError(f"'{text}' isn't a price")
    whole, _, frac = raw.partition(".")
    return int(whole) * 1_000_000 + int((frac + "000000")[:6])


def micros_to_cents(micros: int) -> int:
    """Rounded half up to whole cents."""
    return (micros + 5_000) // 10_000


def add_months(day: date, months: int) -> date:
    index = day.month - 1 + months
    year, month = day.year + index // 12, index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def step(day: date, billing: str) -> date | None:
    """The charge after this one."""
    if billing == "weekly":
        return day + timedelta(days=7)
    if billing in ("monthly", "per_use"):
        return add_months(day, 1)
    if billing == "quarterly":
        return add_months(day, 3)
    if billing == "yearly":
        return add_months(day, 12)
    return None


def upcoming(next_charge: date | None, billing: str, today: date) -> date | None:
    """The next charge on or after today. A date typed months ago keeps rolling forward on its own."""
    if next_charge is None:
        return None
    day, guard = next_charge, 0
    while day < today and guard < 600:
        following = step(day, billing)
        if following is None:
            return None
        day, guard = following, guard + 1
    return day


def per_month(amount_cents: int, billing: str) -> int:
    """A fixed charge as a monthly figure."""
    if billing == "weekly":
        return round(amount_cents * 52 / 12)
    if billing == "quarterly":
        return round(amount_cents / 3)
    if billing == "yearly":
        return round(amount_cents / 12)
    return amount_cents  # monthly, and the fixed base of a pay-per-use charge


def projected(count: int, today: date) -> int:
    """Where a month-to-date count ends up at this pace by the end of the month."""
    if count <= 0:
        return 0
    return round(count * days_in_month(today) / max(today.day, 1))


@dataclass
class Usage:
    units: int              # used so far this month
    month_end: int          # at this pace, by the end of the month
    unit_micros: int
    unit_label: str
    live: bool              # counted by this server, not typed

    @property
    def so_far_cents(self) -> int:
        return micros_to_cents(self.units * self.unit_micros)

    @property
    def month_end_cents(self) -> int:
        return micros_to_cents(self.month_end * self.unit_micros)


@dataclass
class CostLine:
    name: str
    scope: str
    category: str
    billing: str
    charge_cents: int        # what one charge is (for pay-per-use, the fixed base)
    monthly_cents: int       # what it comes to in a month
    next_charge: date | None = None
    status: str = "active"
    confirmed: bool = True
    source: str = "typed"
    note: str | None = None
    cost_id: int | None = None   # None when the line comes from a repeating bill on the Money page
    is_new: bool = False
    usage: Usage | None = None
    last_charged_on: date | None = None
    last_charged_cents: int | None = None
    meter: str | None = None
    units_typed: int | None = None
    to_cut: bool = False

    @property
    def from_bills(self) -> bool:
        return self.cost_id is None

    @property
    def billing_label(self) -> str:
        return BILLING_LABELS.get(self.billing, self.billing)

    @property
    def price_changed(self) -> bool:
        if self.billing == "per_use" or not self.last_charged_cents or not self.charge_cents:
            return False
        return abs(self.last_charged_cents - self.charge_cents) > self.charge_cents * PRICE_CHANGE_SHARE


@dataclass
class ScopeCosts:
    lines: list = field(default_factory=list)
    stopped: list = field(default_factory=list)   # paused or canceled, kept so he can see what he cut
    monthly: int = 0
    usage_so_far: int = 0
    added_recently: int = 0      # monthly total of costs added in the last NEW_DAYS days
    unconfirmed: int = 0
    saved: int = 0               # monthly total of paused and canceled costs
    to_cut: int = 0              # monthly total of costs he marked to cut

    @property
    def yearly(self) -> int:
        return self.monthly * 12

    def by_category(self) -> list:
        totals = {}
        for line in self.lines:
            totals[line.category] = totals.get(line.category, 0) + line.monthly_cents
        return sorted(totals.items(), key=lambda kv: -kv[1])


def _created_day(cost) -> date | None:
    created = getattr(cost, "created_at", None)
    return created.date() if created is not None else None


def cost_line(cost, meter_counts: dict, today: date) -> CostLine:
    usage, monthly = None, per_month(cost.amount_cents or 0, cost.billing)
    if cost.billing == "per_use":
        live = bool(cost.meter) and cost.meter in meter_counts
        units = meter_counts.get(cost.meter, 0) if live else (cost.units_typed or 0)
        # A typed count is a guess for the whole month; a live count is so far, so it is carried to month end.
        month_end = projected(units, today) if live else units
        usage = Usage(units=units, month_end=month_end, unit_micros=cost.unit_micros or 0,
                      unit_label=cost.unit_label or "use", live=live)
        monthly += usage.month_end_cents
    created = _created_day(cost)
    return CostLine(
        name=cost.name, scope=cost.scope, category=cost.category, billing=cost.billing,
        charge_cents=cost.amount_cents or 0, monthly_cents=monthly,
        next_charge=upcoming(cost.next_charge, cost.billing, today), status=cost.status,
        confirmed=bool(cost.confirmed), source=cost.source, note=cost.note, cost_id=cost.id,
        is_new=created is not None and (today - created).days <= NEW_DAYS, usage=usage,
        last_charged_on=cost.last_charged_on, last_charged_cents=cost.last_charged_cents,
        meter=cost.meter, units_typed=cost.units_typed, to_cut=bool(getattr(cost, "to_cut", False)))


def bill_lines(bills, taken: set, today: date) -> list:
    """Repeating bills from the Money page, one line per bill name (its latest entry). A name that is
    already on the Costs page (taken: {(scope, lower name)}) isn't counted twice."""
    latest = {}
    for bill in bills:
        if getattr(bill, "repeats", "once") not in ("weekly", "monthly") or bill.status == "skipped":
            continue
        key = (bill.scope, bill.name.strip().lower())
        if key in taken:
            continue
        if key not in latest or bill.due_date > latest[key].due_date:
            latest[key] = bill
    lines = []
    for bill in latest.values():
        lines.append(CostLine(
            name=bill.name, scope=bill.scope, category=bill.category, billing=bill.repeats,
            charge_cents=bill.amount_cents, monthly_cents=per_month(bill.amount_cents, bill.repeats),
            next_charge=upcoming(bill.due_date if bill.status == "open" else step(bill.due_date, bill.repeats),
                                 bill.repeats, today),
            source="bills", note=bill.note, confirmed=bill.note != "Not confirmed yet"))
    return lines


def summarize(costs, bills, meter_counts: dict, today: date) -> dict:
    """{scope: ScopeCosts}. Active costs and repeating bills count toward the total; paused and canceled
    ones are listed apart, with what they save a month."""
    out = {scope: ScopeCosts() for scope in SCOPES}
    taken = set()
    for cost in costs:
        scope = cost.scope if cost.scope in out else "business"
        line = cost_line(cost, meter_counts, today)
        if cost.status != "canceled":
            taken.add((scope, cost.name.strip().lower()))
        if cost.status == "active":
            out[scope].lines.append(line)
        else:
            out[scope].stopped.append(line)
            out[scope].saved += line.monthly_cents
    for line in bill_lines(bills, taken, today):
        out[line.scope if line.scope in out else "business"].lines.append(line)
    for totals in out.values():
        totals.lines.sort(key=lambda l: (-l.monthly_cents, l.name.lower()))
        totals.stopped.sort(key=lambda l: l.name.lower())
        for line in totals.lines:
            totals.monthly += line.monthly_cents
            if line.usage:
                totals.usage_so_far += line.usage.so_far_cents
            if line.is_new:
                totals.added_recently += line.monthly_cents
            if not line.confirmed:
                totals.unconfirmed += 1
            if line.to_cut:
                totals.to_cut += line.monthly_cents
    return out


def charges_soon(summary: dict, today: date, days: int = 7) -> list:
    """Business and personal charges due in the next `days` days, soonest first."""
    end = today + timedelta(days=days)
    found = [line for totals in summary.values() for line in totals.lines
             if line.next_charge and today <= line.next_charge <= end and line.billing != "per_use"]
    return sorted(found, key=lambda l: (l.next_charge, l.name.lower()))


# --- a chosen date range ----------------------------------------------------------------------------------

# key, label, days, months: a range counts days from today, or whole months for the longer ones.
RANGES = (("1d", "Today", 1, 0), ("3d", "3 days", 3, 0), ("7d", "1 week", 7, 0), ("14d", "2 weeks", 14, 0),
          ("30d", "30 days", 30, 0), ("3m", "3 months", 0, 3), ("6m", "6 months", 0, 6), ("12m", "12 months", 0, 12))
RANGE_KEYS = {key for key, *_ in RANGES}
RANGE_PHRASES = {"1d": "today", "3d": "next 3 days", "7d": "next 7 days", "14d": "next 14 days", "30d": "next 30 days",
                 "3m": "next 3 months", "6m": "next 6 months", "12m": "next 12 months"}
DEFAULT_RANGE = "30d"
DAYS_PER_MONTH = 365.25 / 12


@dataclass
class DatedCharge:
    day: date
    name: str
    scope: str
    amount_cents: int
    confirmed: bool


@dataclass
class RangeView:
    key: str
    label: str
    phrase: str               # "next 7 days", "today"
    start: date
    last_day: date            # inclusive
    days: int
    spread: dict              # {scope: cents} the monthly total spread over these days
    dated: list               # DatedCharge, soonest first
    dated_total: dict         # {scope: cents} charges that fall on a date in the range
    undated: dict             # {scope: count} costs with no next charge date (only in the spread)


def range_view(summary: dict, today: date, key: str | None) -> RangeView:
    """What the costs come to over the chosen range, from today. Two figures: every cost spread evenly over
    the days (so a yearly plan counts its share), and the charges that actually land on a date inside it."""
    key = key if key in RANGE_KEYS else DEFAULT_RANGE
    _, label, days, months = next(r for r in RANGES if r[0] == key)
    end = add_months(today, months) if months else today + timedelta(days=days)
    days = (end - today).days
    spread, dated_total, undated, dated = {}, {}, {}, []
    for scope, totals in summary.items():
        spread[scope] = round(totals.monthly * days / DAYS_PER_MONTH)
        dated_total[scope], undated[scope] = 0, 0
        for line in totals.lines:
            if line.billing == "per_use" and not line.charge_cents:
                continue  # usage only: it's in the spread, but it has no charge date of its own
            day = line.next_charge
            if day is None:
                undated[scope] += 1
                continue
            guard = 0
            while day is not None and day < end and guard < 400:
                if day >= today:
                    dated.append(DatedCharge(day, line.name, scope, line.charge_cents, line.confirmed))
                    dated_total[scope] += line.charge_cents
                day, guard = step(day, line.billing), guard + 1
    dated.sort(key=lambda c: (c.day, c.name.lower()))
    return RangeView(key=key, label=label, phrase=RANGE_PHRASES[key], start=today, last_day=end - timedelta(days=1), days=days,
                     spread=spread, dated=dated, dated_total=dated_total, undated=undated)


# --- costs worth a look before they renew ---------------------------------------------------------------

OVERLAP_CATEGORIES = ("phone", "internet", "software", "ai", "storage", "data", "hosting", "insurance")
CATEGORY_WORDS = {"phone": "phone", "internet": "internet", "software": "software", "ai": "AI",
                  "storage": "storage", "data": "repair data", "hosting": "hosting", "insurance": "insurance"}


@dataclass
class CutItem:
    kind: str          # overlap, price_up, unused, marked
    title: str
    detail: str
    monthly_cents: int  # what it costs a month (for an overlap, all of them together)


def cut_list(summary: dict) -> list:
    """Costs worth a look: ones he marked to cut, several costs doing the same job, a price that went up,
    and pay-per-use plans with a monthly fee that weren't used this month. Only flags; changes nothing."""
    items = []
    for scope, totals in summary.items():
        where = "" if scope == "business" else " (personal)"
        marked = [l for l in totals.lines if l.to_cut]
        for line in marked:
            items.append(CutItem("marked", f"{line.name}{where}", "You marked this to cut. Cancel it with the company, "
                                 "then tap Mark canceled here.", line.monthly_cents))
        groups = {}
        for line in totals.lines:
            if line.category in OVERLAP_CATEGORIES:
                groups.setdefault(line.category, []).append(line)
        for category, lines in groups.items():
            if len(lines) < 2:
                continue
            names = ", ".join(f"{l.name} {_dollars(l.monthly_cents)}" for l in lines[:4])
            items.append(CutItem("overlap", f"{len(lines)} {CATEGORY_WORDS[category]} costs{where}",
                                 f"{names}. Could one of them go?", sum(l.monthly_cents for l in lines)))
        for line in totals.lines:
            if line.price_changed and line.last_charged_cents > line.charge_cents:
                items.append(CutItem("price_up", f"{line.name}{where} went up",
                                     f"Last charge {_dollars(line.last_charged_cents)}, usually "
                                     f"{_dollars(line.charge_cents)}.", line.last_charged_cents - line.charge_cents))
            if line.usage and line.charge_cents and line.usage.live and line.usage.units == 0:
                items.append(CutItem("unused", f"{line.name}{where} not used this month",
                                     f"It still charges {_dollars(line.charge_cents)} a month.", line.charge_cents))
    order = {"marked": 0, "overlap": 1, "price_up": 2, "unused": 3}
    return sorted(items, key=lambda i: (order[i.kind], -i.monthly_cents))


def _dollars(cents_value: int) -> str:
    return f"${cents_value / 100:,.2f}"


# --- typing or pasting costs in ------------------------------------------------------------------------

@dataclass
class CostEntry:
    name: str
    amount_cents: int = 0
    billing: str = "monthly"
    next_charge: date | None = None
    scope: str = "business"
    category: str = "other"
    unit_micros: int = 0
    unit_label: str | None = None
    meter: str | None = None
    units_typed: int | None = None
    confirmed: bool = True
    note: str | None = None


def _billing(word: str) -> str | None:
    return BILLING_WORDS.get(word.strip().lower().replace("-", " "))


def parse_entry(fields: list[str], today: date) -> CostEntry:
    """One cost from its fields: name, amount, then in any order a billing word, a date, business/personal,
    a category, 'each 0.0079 text' for a per-use price, a meter name, 'used 300', 'unconfirmed'."""
    fields = [f.strip() for f in fields]
    if not fields or not fields[0]:
        raise ValueError("needs a name")
    if len(fields) < 2 or not fields[1]:
        raise ValueError("needs an amount (0 for pay-per-use with no base fee)")
    entry = CostEntry(name=fields[0][:80], amount_cents=cents(fields[1]))
    if entry.amount_cents < 0:
        raise ValueError("an amount can't be below zero")
    for raw in fields[2:]:
        word = raw.lower()
        if not word:
            continue
        if _billing(word):
            entry.billing = _billing(word)
        elif word in SCOPES:
            entry.scope = word
        elif word in COST_CATEGORIES:
            entry.category = word
        elif word in METERS:
            entry.meter = word
        elif word in ("unconfirmed", "not confirmed", "?"):
            entry.confirmed = False
        elif word.startswith("each "):
            parts = raw.split(None, 2)
            if len(parts) < 2:
                raise ValueError(f"'{raw}' needs a price, like each 0.0079 text")
            entry.unit_micros = to_micros(parts[1])
            entry.unit_label = (parts[2] if len(parts) > 2 else "use")[:24]
        elif word.startswith("used "):
            count = word[5:].replace(",", "").strip()
            if not count.isdigit():
                raise ValueError(f"'{raw}' needs a number, like used 300")
            entry.units_typed = int(count)
        elif word.startswith("note "):
            entry.note = raw[5:].strip()[:200] or None
        else:
            try:
                entry.next_charge = parse_date(raw, today)
            except ValueError:
                raise ValueError(f"'{raw}' isn't a billing, date, business/personal, category or price") from None
    if entry.unit_micros or entry.meter:
        entry.billing = "per_use"
    if entry.billing == "per_use" and not entry.unit_micros and not entry.amount_cents:
        raise ValueError("a pay-per-use cost needs a price, like each 0.0079 text")
    return entry


def parse_paste(text: str, today: date) -> tuple[list[CostEntry], list[str]]:
    """One cost a line, fields split by |. Lines starting with # are notes. Bad lines are reported by number."""
    entries, problems = [], []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            entries.append(parse_entry(line.split("|"), today))
        except ValueError as exc:
            problems.append(f"Line {number}: {exc}.")
    return entries, problems


# --- finding repeating charges in a bank download ---------------------------------------------------------

NOT_A_COST = ("TRANSFER", "ZELLE", "ATM", "WITHDRAWAL", "CASH", "OVERDRAFT PROTECTION", "VENMO", "DEPOSIT",
              "PAYPAL FROM", "MOBILE PMT", "PMNT SENT", "SENT MONEY", "REFUND")


@dataclass
class FoundCharge:
    name: str
    key: str
    amount_cents: int
    billing: str
    last_day: date
    times: int

    @property
    def next_charge(self) -> date | None:
        return step(self.last_day, self.billing)


def merchant_key(description: str) -> str:
    text = description.upper()
    text = re.sub(r"\d{1,2}/\d{1,2}(/\d{2,4})?", " ", text)
    text = re.sub(r"[#*]\S*", " ", text)
    text = re.sub(r"[^A-Z&' ]", " ", text)
    words = [w for w in text.split() if len(w) > 1 or w == "&"]
    return " ".join(words[:3])


def _title(key: str) -> str:
    return " ".join(w if w in ("&", "AT&T") else w.capitalize() for w in key.split())[:80]


def find_repeating(rows) -> list[FoundCharge]:
    """Charges that come out about every week, month or year for about the same amount. rows are
    finance_plan.StatementRow (money out is negative). Transfers, cash and Zelle are skipped."""
    groups = {}
    for row in rows:
        if row.amount >= 0:
            continue
        key = merchant_key(row.description)
        if not key or any(word in row.description.upper() for word in NOT_A_COST):
            continue
        groups.setdefault(key, []).append(row)
    found = []
    for key, charges in groups.items():
        charges.sort(key=lambda r: r.day)
        amounts = [-r.amount for r in charges]
        typical = median(amounts)
        steady = [r for r in charges if abs(-r.amount - typical) <= typical * 0.2]
        days = sorted({r.day for r in steady})
        if len(days) < 2:
            continue
        gaps = [(b - a).days for a, b in zip(days, days[1:])]
        middle = median(gaps)
        if 6 <= middle <= 8:
            billing = "weekly"
        elif 25 <= middle <= 36:
            billing = "monthly"
        elif 85 <= middle <= 95:
            billing = "quarterly"
        elif 350 <= middle <= 380:
            billing = "yearly"
        else:
            continue
        if billing == "weekly" and len(days) < 3:
            continue
        last = steady[-1]
        found.append(FoundCharge(name=_title(key), key=key, amount_cents=-last.amount, billing=billing,
                                 last_day=last.day, times=len(steady)))
    return sorted(found, key=lambda f: f.name.lower())


def match_existing(found: FoundCharge, costs) -> object | None:
    """The cost already on the page that a found charge belongs to, by name."""
    key = found.key.lower()
    for cost in costs:
        name = re.sub(r"[^a-z&' ]", " ", cost.name.lower()).split()
        if not name:
            continue
        first = name[0]
        if " ".join(name) in key or key in " ".join(name) or (len(first) >= 4 and key.split()[0] == first):
            return cost
    return None
