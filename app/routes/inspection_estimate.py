"""One tap from a Needs attention inspection item to a draft estimate line.

The line is labor, 1.0 hour at the job's labor rate (shop, mobile or diesel, from app/pricing.py),
named after the inspection area and its note so the office sees what was found. It is a draft:
not sent to the customer, editable like any other line. The hour is a placeholder until the
ALLDATA labor time is checked. Shop supplies follow on their own (app/shop_supplies.py).
Nothing here texts or emails anyone.
"""
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import pricing
from app.database import get_db
from app.models import LineItem, RepairOrder, RoInspectionItem
from app.routes.repair_orders import require_user

router = APIRouter()

OFFICE = ("owner", "admin", "office")
PLACEHOLDER_HOURS = 1.0
DIESEL_RE = re.compile(r"diesel|cummins|duramax|power\s*stroke|powerstroke|\btdi\b|\bom6\d\d|sprinter|\b6\.[047]l?\b", re.I)
MOBILE_RE = re.compile(r"service call|mobile|on[\s-]?site|roadside", re.I)


def line_description(item: RoInspectionItem) -> str:
    note = (item.note or "").strip()
    return f"{item.area}: {note}" if note else f"{item.area} (from inspection)"


def rate_kind(ro: RepairOrder) -> str:
    """The labor rate this job already uses, else diesel for a diesel vehicle, else shop."""
    rates = pricing.rates()
    labor = [li for li in ro.line_items if li.item_type == "labor"]
    for kind in ("diesel", "mobile"):
        if any(abs((li.unit_price or 0) - rates[kind]) < 0.005 for li in labor):
            return kind
    if any(MOBILE_RE.search(li.description or "") for li in ro.line_items):
        return "mobile"
    v = ro.vehicle
    vehicle_text = " ".join(str(x) for x in (v.make, v.model, v.trim, v.engine) if x) if v else ""
    if DIESEL_RE.search(vehicle_text):
        return "diesel"
    return "shop"


def on_estimate(ro: RepairOrder, item: RoInspectionItem) -> LineItem | None:
    want = line_description(item).casefold()
    return next((li for li in ro.line_items if (li.description or "").strip().casefold() == want), None)


@router.post("/{ro_id}/inspection/{item_id}/add-to-estimate")
def add_to_estimate(request: Request, ro_id: int, item_id: int, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    if user.role not in OFFICE:
        raise HTTPException(403, "Office access required.")
    ro = db.get(RepairOrder, ro_id)
    if ro is None:
        raise HTTPException(404, "Job not found.")
    item = db.query(RoInspectionItem).filter(RoInspectionItem.id == item_id,
                                             RoInspectionItem.repair_order_id == ro_id).first()
    if item is None:  # the checklist was saved again since the page loaded
        return RedirectResponse(f"/ro/{ro_id}?ins_error=gone#inspection", status_code=303)
    if item.condition != "now":
        return RedirectResponse(f"/ro/{ro_id}?ins_error=condition#inspection", status_code=303)
    existing = on_estimate(ro, item)
    if existing is not None:
        return RedirectResponse(f"/ro/{ro_id}?ins_added={existing.id}&ins_dup=1#inspection", status_code=303)
    invoice = next((inv for inv in ro.invoices if inv.status != "void"), None)
    if invoice and (invoice.status != "draft" or invoice.customer_signed_at):
        return RedirectResponse(f"/ro/{ro_id}?ins_error=invoiced#inspection", status_code=303)
    li = LineItem(repair_order_id=ro_id, description=line_description(item), item_type="labor",
                  quantity=PLACEHOLDER_HOURS, unit_price=round(pricing.rate_for(rate_kind(ro)), 2))
    db.add(li)
    db.flush()
    if invoice:  # a draft invoice keeps up with the job
        from app.routes.invoices import refresh_draft
        db.refresh(ro)
        refresh_draft(db, invoice, ro)
    db.commit()
    return RedirectResponse(f"/ro/{ro_id}?ins_added={li.id}#inspection", status_code=303)
