from html import escape

from fastapi import APIRouter, Request, Depends, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session
from app.database import get_db
from app.models import RepairOrder
from app.auth import get_current_user
from app.config import GROQ_API_KEY
from app.pricing import rates
from groq import Groq
from app.groq_models import text_model
from app import usage_meter

router = APIRouter()


def require_user(request, db):
    try:
        return get_current_user(request, db)
    except HTTPException:
        return None


def get_vehicle_context(ro: RepairOrder) -> str:
    v = ro.vehicle
    year = v.year or "Unknown year"
    make = v.make or "Unknown make"
    model = v.model or "Unknown model"
    engine = v.engine or ""
    mileage = f"{ro.mileage_in:,} miles" if ro.mileage_in else "unknown mileage"
    engine_str = f" ({engine})" if engine else ""
    return f"{year} {make} {model}{engine_str} at {mileage}"


def call_claude(prompt: str) -> str:
    if not GROQ_API_KEY:
        return "AI assist not configured. Set GROQ_API_KEY in your environment."
    client = Groq(api_key=GROQ_API_KEY)
    usage_meter.record("ai_calls")  # Costs page: counts paid AI calls; never raises
    response = client.chat.completions.create(
        model=text_model(),
        max_tokens=1024,
        messages=[{"role": "user", "content": prompt}]
    )
    return response.choices[0].message.content


@router.post("/suggest-diagnostic/{ro_id}", response_class=HTMLResponse)
def suggest_diagnostic(request: Request, ro_id: int, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if not user:
        return HTMLResponse("<p class='text-red-400'>Not authenticated</p>")

    ro = db.query(RepairOrder).filter(RepairOrder.id == ro_id).first()
    if not ro:
        return HTMLResponse("<p class='text-red-400'>RO not found</p>")

    vehicle_ctx = get_vehicle_context(ro)
    concern = ro.concern or "No concern listed"
    notes = ro.tech_notes or "No tech notes yet"

    prompt = f"""You are a master automotive technician at a shop that services everyday daily-driver vehicles of all makes, plus deep diesel and fleet expertise (Ford Powerstroke 6.0L/6.7L, Cummins, Duramax, Mercedes Sprinter, and commercial fleet vehicles).

Vehicle: {vehicle_ctx}
Customer concern: {concern}
Tech notes so far: {notes}

Provide a structured diagnostic approach:
1. Most likely causes (ranked by probability for this specific platform)
2. Key tests/checks to perform first
3. Any platform-specific failure patterns or known issues to watch for
4. Estimated diagnostic time

Be specific to the vehicle platform. Keep it practical and actionable for a working tech."""

    result = call_claude(prompt)
    return HTMLResponse(f'<div class="prose prose-invert max-w-none text-sm whitespace-pre-wrap">{escape(result or "")}</div>')


@router.post("/draft-line-items/{ro_id}", response_class=HTMLResponse)
def draft_line_items(request: Request, ro_id: int, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if not user:
        return HTMLResponse("<p class='text-red-400'>Not authenticated</p>")

    ro = db.query(RepairOrder).filter(RepairOrder.id == ro_id).first()
    if not ro:
        return HTMLResponse("<p class='text-red-400'>RO not found</p>")

    vehicle_ctx = get_vehicle_context(ro)
    notes = ro.tech_notes or "No tech notes"
    approved_rates = rates()

    prompt = f"""You are a shop management assistant for Imperial Auto Care, a repair shop serving everyday daily-driver customers as well as diesel and commercial fleet vehicles.

Vehicle: {vehicle_ctx}
Tech notes / work performed: {notes}

Convert these tech notes into invoice line items. Format as a markdown table with columns:
| Description | Type | Qty | Unit Price |

Pricing guidelines (staff-review draft only; never send or save as an approved estimate):
- In-shop labor: ${approved_rates["shop"]:.2f}/hr
- Mobile labor: ${approved_rates["mobile"]:.2f}/hr, with separately approved call-out and travel
- Diesel labor: ${approved_rates["diesel"]:.2f}/hr
- Customer-supplied-parts labor: ${approved_rates["cspr"]:.2f}/hr, subject to job-specific exceptions
- Type is one of: labor, part, sublet, misc
- There is NO approved universal parts markup. Do not invent or apply a percentage.
- Vendor cost, "my cost" and supplier price are PRIVATE: never present them as customer selling prices.
- Never invent a parts selling price, labor time, service fees, or taxes. For an unverified amount put REVIEW REQUIRED in Unit Price.
- Apply labor rates only when labor time and rate category are verified; this is a draft for staff review, not work authorization.

Be specific with descriptions. Separate labor and parts into individual line items."""

    result = call_claude(prompt)
    return HTMLResponse(f'<div class="prose prose-invert max-w-none text-sm">{escape(result or "")}</div>')


@router.post("/suggest-upsells/{ro_id}", response_class=HTMLResponse)
def suggest_upsells(request: Request, ro_id: int, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if not user:
        return HTMLResponse("<p class='text-red-400'>Not authenticated</p>")

    ro = db.query(RepairOrder).filter(RepairOrder.id == ro_id).first()
    if not ro:
        return HTMLResponse("<p class='text-red-400'>RO not found</p>")

    vehicle_ctx = get_vehicle_context(ro)
    concern = ro.concern or ""
    notes = ro.tech_notes or ""

    prompt = f"""You are an experienced service advisor for a shop that serves everyday daily-driver customers as well as diesel and fleet vehicles. Your job is to identify legitimate upsell and maintenance opportunities based on the vehicle in the shop.

Vehicle: {vehicle_ctx}
Current concern: {concern}
Work being performed: {notes}

Suggest 3-5 relevant additional services or inspections to recommend to the customer. Focus on:
- Mileage-appropriate preventive maintenance
- Platform-specific known wear items (e.g., FICM on 6.0L Powerstroke, CP4 fuel pump on 6.7L Cummins, transfer case fluid on Sprinter)
- Items that make sense to do while the vehicle is already apart
- High-value, high-likelihood failure items for this platform

For each suggestion include: what to check/do, why it matters for this specific vehicle, and approximate add-on revenue.
Keep it honest — only suggest things that genuinely benefit the customer."""

    result = call_claude(prompt)
    return HTMLResponse(f'<div class="prose prose-invert max-w-none text-sm whitespace-pre-wrap">{escape(result or "")}</div>')
