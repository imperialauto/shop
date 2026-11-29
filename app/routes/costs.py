"""Owner-only Costs page: every recurring subscription, service and pay-per-use charge, with a live
monthly total, so new costs can't pile up unseen.

Where the figures come from:
- Costs he types or pastes here (app/cost_model.py RecurringCost).
- Repeating bills already on the Money page (weekly and monthly), read live, never copied.
- Live meters for pay-per-use charges: texts from the shop line's message log and AI calls counted by
  this server (app/usage_meter.py), priced at the per-use price he sets.
- A bank's CSV download: finds charges that repeat, adds new ones as "not confirmed" and updates the
  last charge of ones already here. The file is read once and not kept.

Pausing or canceling a cost here only takes it out of the total. It doesn't cancel anything with the company.
"""
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import cost_plan as cplan
from app import finance_plan as plan
from app import usage_meter
from app.cost_model import BILLINGS, COST_CATEGORIES, RecurringCost
from app.database import get_db
from app.finance_model import SCOPES, FinanceBill, FinanceChange
from app.routes.finance import _owner, phoenix_today
from app.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))
NOT_SET_UP = "The cost tracker isn't set up on this server yet, so nothing was saved."
MAX_STATEMENT_BYTES = 2_000_000
ACTIONS = ("confirm", "pause", "resume", "cancel", "delete", "edit", "cut", "keep")
PASTE_HELP = ("One cost a line: name | amount | then any of: monthly, yearly, weekly, quarterly, per use | "
              "next charge date | business or personal | category | each 0.0079 text | texts_out | used 300 | unconfirmed")


def _back(notice: str = "", problems: list[str] | None = None, range_key: str = "") -> RedirectResponse:
    query = [("range", range_key)] if range_key in cplan.RANGE_KEYS and range_key != cplan.DEFAULT_RANGE else []
    if notice:
        query.append(("notice", notice))
    query += [("problem", p) for p in (problems or [])[:10]]
    return RedirectResponse("/finance/costs" + (f"?{urlencode(query)}" if query else ""), status_code=303)


def _log(db: Session, actor: str, action: str, detail: str):
    db.add(FinanceChange(actor=actor, action=action, detail=detail[:2000]))


def _usd(amount_cents: int) -> str:
    return f"${amount_cents / 100:,.2f}"


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def costs_page(request: Request, db: Session = Depends(get_db)):
    try:
        user = _owner(request, db)
    except HTTPException as exc:
        if exc.status_code == 401:
            return RedirectResponse("/login", status_code=302)
        raise
    today = phoenix_today()
    ready = True
    try:
        costs = db.query(RecurringCost).all()
    except SQLAlchemyError:
        db.rollback()
        ready, costs = False, []
    try:
        bills = db.query(FinanceBill).all()
    except SQLAlchemyError:
        db.rollback()
        bills = []
    meters = usage_meter.counts(db, today) if ready else {}
    summary = cplan.summarize(costs, bills, meters, today)
    view = cplan.range_view(summary, today, request.query_params.get("range"))
    return templates.TemplateResponse("finance/costs.html", {
        "request": request,
        "user": user,
        "ready": ready,
        "today": today,
        "business": summary["business"],
        "personal": summary["personal"],
        "soon": cplan.charges_soon(summary, today),
        "view": view,
        "ranges": cplan.RANGES,
        "cuts": cplan.cut_list(summary),
        "meters": meters,
        "meter_names": usage_meter.METERS,
        "month_label": today.strftime("%B"),
        "billings": BILLINGS,
        "billing_labels": cplan.BILLING_LABELS,
        "categories": COST_CATEGORIES,
        "scopes": SCOPES,
        "paste_help": PASTE_HELP,
        "notice": request.query_params.get("notice", "")[:300],
        "problems": [p[:200] for p in request.query_params.getlist("problem")[:10]],
    })


def _add_entry(db: Session, entry: cplan.CostEntry, actor: str, source: str = "typed") -> tuple[bool, str]:
    """Adds one cost, or updates the one with the same name and scope. Returns (added, message)."""
    existing = (db.query(RecurringCost)
                .filter(RecurringCost.scope == entry.scope, RecurringCost.status != "canceled").all())
    same = next((c for c in existing if c.name.strip().lower() == entry.name.strip().lower()), None)
    fields = dict(amount_cents=entry.amount_cents, billing=entry.billing, category=entry.category,
                  unit_micros=entry.unit_micros, unit_label=entry.unit_label, meter=entry.meter,
                  units_typed=entry.units_typed, confirmed=entry.confirmed)
    if entry.next_charge:
        fields["next_charge"] = entry.next_charge
    if entry.note:
        fields["note"] = entry.note
    if same is not None:
        for key, value in fields.items():
            setattr(same, key, value)
        same.updated_at = datetime.now(timezone.utc)
        _log(db, actor, "cost_updated", f"{same.name} {plan.dollars(entry.amount_cents)} {entry.billing}")
        return False, same.name
    db.add(RecurringCost(name=entry.name, scope=entry.scope, source=source, status="active", **fields))
    _log(db, actor, "cost_added", f"{entry.name} {plan.dollars(entry.amount_cents)} {entry.billing} ({source})")
    return True, entry.name


async def _save(request: Request, db: Session, work) -> RedirectResponse:
    user = _owner(request, db)
    form = await request.form()
    try:
        notice, problems = work(form, user, phoenix_today())
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        return _back("", [NOT_SET_UP], str(form.get("range", "")))
    return _back(notice, problems, str(form.get("range", "")))


@router.post("/add")
async def add(request: Request, db: Session = Depends(get_db)):
    """The tap-friendly form, built into one entry and saved the same way as a pasted line."""
    def work(form, user, today):
        get = lambda key: str(form.get(key, "") or "").replace("|", " ").strip()
        fields = [get("name"), get("amount") or "0", get("billing") or "monthly", get("scope") or "business",
                  get("category") or "other"]
        if get("next_charge"):
            fields.append(get("next_charge"))
        if get("unit_price"):
            fields.append(f"each {get('unit_price')} {get('unit_label') or 'use'}")
        if get("meter"):
            fields.append(get("meter"))
        if get("units_typed"):
            fields.append(f"used {get('units_typed')}")
        if get("note"):
            fields.append(f"note {get('note')}")
        try:
            entry = cplan.parse_entry(fields, today)
        except ValueError as exc:
            return "", [str(exc).capitalize() + "."]
        added, name = _add_entry(db, entry, user.username)
        return (f"Added {name}." if added else f"Updated {name}."), []
    return await _save(request, db, work)


@router.post("/paste")
async def paste(request: Request, db: Session = Depends(get_db)):
    def work(form, user, today):
        entries, problems = cplan.parse_paste(str(form.get("costs", ""))[:20000], today)
        added = updated = 0
        for entry in entries[:200]:
            was_added, _ = _add_entry(db, entry, user.username)
            db.flush()
            added, updated = added + was_added, updated + (not was_added)
        parts = [f"Added {added}" if added else "", f"updated {updated}" if updated else ""]
        notice = " and ".join(p for p in parts if p)
        return (notice[0].upper() + notice[1:] + f" cost{'s' if added + updated != 1 else ''}." if notice else ""), problems
    return await _save(request, db, work)


@router.post("/statement")
async def statement(request: Request, file: UploadFile = File(...), db: Session = Depends(get_db)):
    """A bank's CSV download: adds charges that repeat and aren't here yet (not confirmed), and records the
    latest charge of ones that are. Run it again each month to keep amounts current. The file isn't saved."""
    user = _owner(request, db)
    raw = await file.read(MAX_STATEMENT_BYTES + 1)
    if len(raw) > MAX_STATEMENT_BYTES:
        return _back("", ["That file is too big. Download a shorter date range, two or three months."])
    today = phoenix_today()
    rows, problems = plan.parse_statement(raw.decode("utf-8-sig", errors="replace"), today)
    if not rows:
        return _back("", problems or ["No transactions found in that file."])
    found = cplan.find_repeating(rows)
    try:
        costs = db.query(RecurringCost).filter(RecurringCost.status != "canceled").all()
        bills = [b for b in db.query(FinanceBill).all() if b.repeats in ("weekly", "monthly")]
        added, refreshed, raised, on_bills = [], 0, [], 0
        for charge in found:
            if cplan.match_existing(charge, bills) is not None:
                on_bills += 1
                continue
            cost = cplan.match_existing(charge, costs)
            if cost is not None:
                if cost.last_charged_on is None or charge.last_day >= cost.last_charged_on:
                    if cost.amount_cents and cost.billing != "per_use" and \
                            abs(charge.amount_cents - cost.amount_cents) > cost.amount_cents * cplan.PRICE_CHANGE_SHARE:
                        raised.append(f"{cost.name} was {_usd(cost.amount_cents)}, last charge {_usd(charge.amount_cents)}")
                    cost.last_charged_on, cost.last_charged_cents = charge.last_day, charge.amount_cents
                    if cost.next_charge is None:
                        cost.next_charge = charge.next_charge
                    cost.updated_at = datetime.now(timezone.utc)
                    refreshed += 1
                continue
            new = RecurringCost(name=charge.name, scope="business", category="other", billing=charge.billing,
                                amount_cents=charge.amount_cents, next_charge=charge.next_charge,
                                last_charged_on=charge.last_day, last_charged_cents=charge.amount_cents,
                                status="active", confirmed=False, source="bank",
                                note=f"Found {charge.times} charges in a bank download")
            db.add(new)
            costs.append(new)
            added.append(charge.name)
        _log(db, user.username, "cost_statement", f"read {len(rows)} rows, {len(found)} repeating, added {len(added)}")
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        return _back("", [NOT_SET_UP])
    notes = [f"Read {len(rows)} transactions and found {len(found)} charge{'s' if len(found) != 1 else ''} that repeat."]
    if added:
        notes.append(f"Added {len(added)} to check: {', '.join(added[:8])}{' and more' if len(added) > 8 else ''}.")
    if refreshed:
        notes.append(f"Updated the last charge on {refreshed}.")
    if on_bills:
        notes.append(f"{on_bills} already on your bills list.")
    return _back(" ".join(notes), [f"Price changed: {r}." for r in raised])


@router.post("/{cost_id}/{action}")
async def cost_action(cost_id: int, action: str, request: Request, db: Session = Depends(get_db)):
    if action not in ACTIONS:
        raise HTTPException(404)

    def work(form, user, today):
        cost = db.get(RecurringCost, cost_id)
        if cost is None:
            return "", ["That cost is gone."]
        cost.updated_at = datetime.now(timezone.utc)
        if action == "confirm":
            cost.confirmed = True
            _log(db, user.username, "cost_confirmed", cost.name)
            return f"{cost.name} is confirmed.", []
        if action == "pause":
            cost.status = "paused"
            _log(db, user.username, "cost_paused", cost.name)
            return f"{cost.name} is paused here and left out of the total. It's still active with the company until you stop it there.", []
        if action == "resume":
            cost.status, cost.ended_on = "active", None
            _log(db, user.username, "cost_resumed", cost.name)
            return f"{cost.name} is back in the total.", []
        if action == "cancel":
            cost.status, cost.ended_on = "canceled", today
            _log(db, user.username, "cost_canceled", cost.name)
            return f"Marked {cost.name} canceled. This only changes the dashboard, not the account with the company.", []
        if action == "cut":
            cost.to_cut = True
            _log(db, user.username, "cost_marked_to_cut", cost.name)
            return f"{cost.name} is on your cut list. Nothing is canceled with the company.", []
        if action == "keep":
            cost.to_cut = False
            _log(db, user.username, "cost_kept", cost.name)
            return f"{cost.name} is off your cut list.", []
        if action == "delete":
            _log(db, user.username, "cost_deleted", f"{cost.name} {plan.dollars(cost.amount_cents)} {cost.billing}")
            db.delete(cost)
            return f"Removed {cost.name} from the list.", []
        # edit: amount, next charge, this month's use, per-use price, billing, category, scope, meter
        get = lambda key: str(form.get(key, "") or "").strip()
        try:
            if get("amount"):
                amount = plan.cents(get("amount"))
                if amount < 0:
                    raise ValueError("an amount can't be below zero")
                cost.amount_cents = amount
            if get("next_charge"):
                cost.next_charge = plan.parse_date(get("next_charge"), today)
            if get("unit_price"):
                cost.unit_micros = cplan.to_micros(get("unit_price"))
            if get("units_typed"):
                if not get("units_typed").replace(",", "").isdigit():
                    raise ValueError(f"'{get('units_typed')}' isn't a count")
                cost.units_typed = int(get("units_typed").replace(",", ""))
        except ValueError as exc:
            db.rollback()  # a bad field saves nothing, so the cost isn't left half changed
            return "", [str(exc).capitalize() + "."]
        if get("billing") in BILLINGS:
            cost.billing = get("billing")
        if get("category") in COST_CATEGORIES:
            cost.category = get("category")
        if get("scope") in SCOPES:
            cost.scope = get("scope")
        if get("meter") in usage_meter.METERS or form.get("meter") == "":
            cost.meter = get("meter") or None
        _log(db, user.username, "cost_edited", f"{cost.name} {plan.dollars(cost.amount_cents)} {cost.billing}")
        return f"Saved {cost.name}.", []
    return await _save(request, db, work)
