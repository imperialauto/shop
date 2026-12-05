from fastapi import APIRouter, Request, HTTPException, Depends, Form, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from app.templating import Jinja2Templates
from sqlalchemy.orm import Session
from groq import AsyncGroq
from app.groq_models import text_model, vision_model
import json, base64, html, os, secrets, io
from xml.sax.saxutils import escape as xml_escape
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.database import get_db
from app.auth import get_current_user
from app.config import GROQ_API_KEY
from app import usage_meter

router = APIRouter()


def apply_shop_rates(data: dict) -> dict:
    """The shop's own rates decide the price. The AI only suggests hours and a rate type."""
    from app import pricing
    kind = data.get("rate_type") if data.get("rate_type") in ("shop", "mobile", "diesel", "cspr") else "shop"
    hours = max(float(data.get("labor_hours", 0) or 0), 0.0)
    rate = pricing.rate_for(kind)
    low, high = max(float(data.get("parts_low", 0) or 0), 0.0), max(float(data.get("parts_high", 0) or 0), 0.0)
    labor = round(hours * rate, 2)
    data.update(rate_type=kind, labor_hours=hours, labor_rate=rate, labor_total=labor,
                parts_low=low, parts_high=max(high, low), total_low=labor + low, total_high=labor + max(high, low))
    return data
templates = Jinja2Templates(
    directory=os.path.join(os.path.dirname(__file__), "..", "templates")
)

EXTRACT_ESTIMATE_SYSTEM = """You are a repair estimator for Imperial Auto Care, an automotive and diesel repair shop in Glendale, AZ.
Choose rate_type for the job: "shop" for in-shop work, "mobile" for work at the customer's location, "diesel" for diesel vehicles, "cspr" when the customer supplies the parts. The shop sets the hourly rate; do not put dollar rates in your answer.
Parts prices are rough guesses only. The shop will check real prices before quoting. Never add a markup.

The shop owner has shared a customer conversation (pasted text or a screenshot). Extract vehicle info and generate an estimate.

CRITICAL — ONE-TIME-USE (OTU) PARTS KNOWLEDGE:
You must flag any OTU/TTY parts relevant to this job. Common examples by platform:
- 6.0L Powerstroke: head bolts (TTY), EGR cooler gaskets, oil cooler o-rings, injector cup o-rings, valley cover gasket
- 6.7L Powerstroke: EGR cooler outlet gasket, turbo pedestal o-rings, DPF/DOC gaskets, EGR valve gasket
- 6.6L Duramax LLY/LBZ/LMM: head bolts (TTY), injector return line o-rings, valley cover gasket, EGR valve gasket
- 6.6L Duramax LML/L5P: CP4 high-pressure fuel lines (crimped OTU), fuel rail return lines, head bolts (TTY)
- Cummins 5.9/6.7: head bolts (TTY), injector copper crush washers, injector hold-down hardware, flywheel bolts (some)
- All platforms: any stretch/TTY bolt, copper banjo crush washers, exhaust manifold bolts (heat-stressed — always inspect/replace), combustion seal washers

Output ONLY this JSON (nothing else before or after):
{
  "name": "customer name or Unknown",
  "year": 2019,
  "make": "Ford",
  "model": "F-250",
  "engine": "6.7L Powerstroke diesel",
  "mileage": 120000,
  "complaint": "what the customer wants done",
  "missing_info": [],
  "summary": "one-line job description",
  "labor_hours": 4.5,
  "rate_type": "diesel",
  "parts_low": 800,
  "parts_high": 1100,
  "notes": "important caveats, diesel-specific watch items, recommended upsells",
  "needs_inspection": false,
  "otu_parts": ["6.0L head bolts (TTY — must replace)", "EGR cooler gaskets (one-time-use)"]
}

Rules:
- If mileage unknown, use 0 and add "mileage" to missing_info
- Add any fields you had to guess to missing_info
- needs_inspection=true only when you genuinely cannot estimate without seeing the vehicle
- Use typical flat-rate labor times as a starting point; the shop confirms ALLDATA time
- Apply diesel expertise for Powerstroke, Duramax, Cummins
- otu_parts should be [] if no OTU parts apply to this job"""


@router.get("/", response_class=HTMLResponse)
async def estimate_gen_page(request: Request, db: Session = Depends(get_db)):
    """Estimates are the jobs waiting on the customer's approval. The old AI estimate
    guesser is gone; its page sends you there."""
    try:
        get_current_user(request, db)
    except HTTPException:
        return RedirectResponse("/login", status_code=302)
    return RedirectResponse("/ro/?status=waiting_approval", status_code=302)


@router.post("/generate", response_class=HTMLResponse)
async def generate_from_input(
    request: Request,
    db: Session = Depends(get_db),
    conversation_text: str = Form(default=""),
    screenshot: UploadFile = File(default=None),
):
    try:
        user = get_current_user(request, db)
    except HTTPException:
        return RedirectResponse("/login", status_code=302)

    # Build message content — image takes priority over text
    if screenshot and screenshot.filename:
        img_bytes = await screenshot.read()
        img_b64 = base64.standard_b64encode(img_bytes).decode()
        media_type = screenshot.content_type or "image/jpeg"
        content = [
            {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{img_b64}"}},
            {
                "type": "text",
                "text": "Read this screenshot of a customer text conversation. Extract the vehicle info and complaint, then generate the repair estimate.",
            },
        ]
    elif conversation_text.strip():
        content = [{"type": "text", "text": f"Customer conversation:\n\n{conversation_text.strip()}"}]
    else:
        return HTMLResponse(
            '<p class="text-red-400 text-sm">Paste a conversation or upload a screenshot first.</p>'
        )

    client = AsyncGroq(api_key=GROQ_API_KEY)
    # Use vision model for images, text model for pasted text
    if screenshot and screenshot.filename:
        model = vision_model()
        if model is None:
            return HTMLResponse('<p class="text-red-400 text-sm">Reading screenshots is turned off. Paste the conversation text instead.</p>')
    else:
        model = text_model()
    try:
        usage_meter.record_soon("ai_calls")  # Costs page: counts paid AI calls; never raises
        response = await client.chat.completions.create(
            model=model,
            max_tokens=900,
            messages=[
                {"role": "system", "content": EXTRACT_ESTIMATE_SYSTEM},
                {"role": "user", "content": content},
            ],
        )
        text = response.choices[0].message.content.strip()
        start = text.find("{")
        end = text.rfind("}") + 1
        data = json.loads(text[start:end])
    except Exception as e:
        return HTMLResponse(
            f'<p class="text-red-400 text-sm">Error generating estimate: {html.escape(str(e))}</p>'
        )
    data = apply_shop_rates(data)
    shown = {k: html.escape(str(v)) if isinstance(v, str) else v for k, v in data.items()}

    estimate_json = json.dumps(data)

    missing = [html.escape(str(m)) for m in data.get("missing_info", [])]
    missing_html = ""
    if missing:
        missing_html = f"""
        <div class="bg-yellow-900 bg-opacity-30 border border-yellow-700 rounded p-3 text-sm text-yellow-300">
          ⚠ Had to guess or couldn't find: <strong>{', '.join(missing)}</strong>. Double-check before sending.
        </div>"""

    otu = data.get("otu_parts", [])
    otu_html = ""
    if otu:
        otu_items = "".join(f"<li>{html.escape(str(p))}</li>" for p in otu)
        otu_html = f"""
        <div class="bg-red-900 bg-opacity-40 border border-red-700 rounded p-3 text-sm">
          <div class="text-red-300 font-bold mb-1">🔴 ONE-TIME-USE PARTS — Order before starting</div>
          <ul class="text-red-200 text-xs space-y-0.5 list-disc list-inside">{otu_items}</ul>
        </div>"""

    parts_warning = """
        <div class="bg-yellow-900 bg-opacity-30 border border-yellow-700 rounded p-3 text-sm text-yellow-300">
          Parts prices are rough AI guesses. Check AutoZonePro and ALLDATA time before sending any price.
        </div>"""
    if data.get("needs_inspection"):
        estimate_block = """
        <div class="bg-plum-900 border border-plum-600 rounded p-4 text-stone-300 text-sm">
          <p class="font-semibold text-gold-300 mb-1">Inspection Required</p>
          <p>Can't give a solid number without seeing the vehicle first. Let them know to bring it in.</p>
        </div>"""
    else:
        lh = float(data.get("labor_hours", 0) or 0)
        lr = float(data.get("labor_rate", 150) or 150)
        lt = float(data.get("labor_total", 0) or 0)
        pl = float(data.get("parts_low", 0) or 0)
        ph = float(data.get("parts_high", 0) or 0)
        tl = float(data.get("total_low", 0) or 0)
        th = float(data.get("total_high", 0) or 0)
        estimate_block = f"""
        <div class="bg-plum-900 rounded p-3 text-sm mb-2">
          <div class="text-stone-400 text-xs uppercase tracking-wide mb-2">Labor — adjust if needed</div>
          <div class="flex gap-2 items-center mb-1">
            <input id="lh" type="number" step="0.5" min="0" value="{lh}"
              class="form-input w-20 text-center" onchange="recalc()" />
            <span class="text-stone-400 text-xs">hrs @</span>
            <input id="lr" type="number" step="5" min="0" value="{lr}"
              class="form-input w-20 text-center" onchange="recalc()" />
            <span class="text-stone-400 text-xs">/hr =</span>
            <span id="lt" class="text-gold-300 font-semibold">${lt:,.0f}</span>
          </div>
        </div>
        <div class="grid grid-cols-2 gap-3 text-sm mb-2">
          <div class="bg-plum-900 rounded p-3">
            <div class="text-stone-400 text-xs uppercase tracking-wide mb-1">Parts (unverified guess)</div>
            <div class="text-stone-200">${pl:,.0f} – ${ph:,.0f}</div>
          </div>
          <div class="bg-plum-900 rounded p-3">
            <div class="text-stone-400 text-xs uppercase tracking-wide mb-1">Total Estimate</div>
            <div id="total" class="text-gold-400 font-bold">${tl:,.0f} – ${th:,.0f}</div>
          </div>
        </div>
        <script>
          const parts_low={pl}, parts_high={ph};
          function recalc() {{
            const lh=parseFloat(document.getElementById('lh').value)||0;
            const lr=parseFloat(document.getElementById('lr').value)||0;
            const lt=lh*lr;
            document.getElementById('lt').textContent='$'+lt.toLocaleString('en-US',{{maximumFractionDigits:0}});
            const tl=lt+parts_low, th=lt+parts_high;
            document.getElementById('total').textContent='$'+tl.toLocaleString('en-US',{{maximumFractionDigits:0}})+' – $'+th.toLocaleString('en-US',{{maximumFractionDigits:0}});
            // Update hidden JSON for PDF/RO
            const d=JSON.parse(document.getElementById('est-json').value);
            d.labor_hours=lh; d.labor_rate=lr; d.labor_total=lt; d.total_low=tl; d.total_high=th;
            document.querySelectorAll('.est-json-input').forEach(el=>el.value=JSON.stringify(d));
          }}
        </script>"""

    notes_html = ""
    if data.get("notes"):
        notes_html = f"""
        <div class="text-xs text-stone-400 bg-plum-900 rounded p-3">
          <span class="font-semibold text-stone-300">Notes:</span> {shown['notes']}
        </div>"""

    year = shown.get("year", "")
    make = shown.get("make", "")
    model = shown.get("model", "")
    engine = shown.get("engine", "")
    try:
        mileage = int(data.get("mileage", 0) or 0)
    except (TypeError, ValueError):
        mileage = 0
    name = shown.get("name", "Unknown")
    complaint = shown.get("complaint", "")
    summary = shown.get("summary", complaint)
    safe_json = html.escape(estimate_json, quote=True)

    return HTMLResponse(f"""
    <div class="card space-y-3">
      <h2 class="text-gold-300 font-semibold">Estimate Ready</h2>

      {missing_html}
      {parts_warning}
      {otu_html}

      <div class="grid grid-cols-2 gap-3 text-sm">
        <div>
          <div class="text-stone-400 text-xs uppercase tracking-wide mb-1">Customer</div>
          <div class="text-stone-200 font-medium">{name}</div>
        </div>
        <div>
          <div class="text-stone-400 text-xs uppercase tracking-wide mb-1">Vehicle</div>
          <div class="text-stone-200 font-medium">{year} {make} {model}</div>
          <div class="text-stone-400 text-xs">{engine}</div>
        </div>
        <div>
          <div class="text-stone-400 text-xs uppercase tracking-wide mb-1">Mileage</div>
          <div class="text-stone-200">{mileage:,} mi</div>
        </div>
        <div>
          <div class="text-stone-400 text-xs uppercase tracking-wide mb-1">Complaint</div>
          <div class="text-stone-200">{complaint}</div>
        </div>
      </div>

      <div>
        <div class="text-stone-400 text-xs uppercase tracking-wide mb-1">Job</div>
        <div class="text-stone-200 text-sm font-medium">{summary}</div>
      </div>

      {estimate_block}
      {notes_html}

      <!-- Hidden master JSON (updated by recalc()) -->
      <input id="est-json" type="hidden" value="{safe_json}" />

      <div class="border-t border-plum-700 pt-3 space-y-3">
        <!-- PDF download -->
        <form method="post" action="/estimates/pdf" target="_blank">
          <input class="est-json-input" type="hidden" name="estimate_json" value="{safe_json}" />
          <button type="submit" class="btn-secondary w-full">⬇ Download PDF Estimate</button>
        </form>

        <!-- Create RO -->
        <form hx-post="/estimates/create-ro" hx-target="#ro-result" hx-swap="innerHTML">
          <input class="est-json-input" type="hidden" name="estimate_json" value="{safe_json}" />
          <div class="flex items-end gap-3">
            <div class="flex-1">
              <label class="form-label">Customer phone (optional)</label>
              <input type="text" name="phone_number" placeholder="+16025551234" class="form-input" />
            </div>
            <button type="submit" class="btn-primary whitespace-nowrap">Create Draft RO</button>
          </div>
        </form>
        <div id="ro-result"></div>
      </div>
    </div>
    """)


@router.post("/create-ro", response_class=HTMLResponse)
async def create_ro_from_estimate(
    request: Request,
    db: Session = Depends(get_db),
    estimate_json: str = Form(...),
    phone_number: str = Form(default=""),
):
    try:
        get_current_user(request, db)
    except HTTPException:
        return RedirectResponse("/login", status_code=302)

    data = json.loads(estimate_json)

    from app import pricing
    from app.models import Customer, Vehicle, RepairOrder, LineItem

    customer = None
    normalized = ""
    if phone_number.strip():
        digits = "".join(c for c in phone_number if c.isdigit())[-10:]
        normalized = "+1" + digits if len(digits) == 10 else ""
        # Match however the number was saved before, by its last ten digits.
        from app import phone_lookup
        customer = next((c for c in (phone_lookup.candidates(db, digits) if digits else [])
                         if "".join(ch for ch in c.phone if ch.isdigit())[-10:] == digits), None)

    if not customer:
        parts = data.get("name", "Unknown").split(maxsplit=1)
        customer = Customer(
            first_name=parts[0],
            last_name=parts[1] if len(parts) > 1 else "",
            phone=normalized or phone_number.strip(),
        )
        db.add(customer)
        db.flush()

    mileage = int(data.get("mileage", 0) or 0)
    year = int(data.get("year", 0) or 0)
    make, model = (data.get("make") or "").strip(), (data.get("model") or "").strip()
    # A returning customer's vehicle is reused instead of copied.
    vehicle = next((v for v in db.query(Vehicle).filter(Vehicle.customer_id == customer.id).all()
                    if (v.year or 0) == year and (v.make or "").lower() == make.lower() and (v.model or "").lower() == model.lower()), None)
    if vehicle is None:
        vehicle = Vehicle(customer_id=customer.id, year=year, make=make, model=model,
                          engine=data.get("engine", ""), mileage=mileage)
        db.add(vehicle)
        db.flush()
    elif mileage and mileage > (vehicle.mileage or 0):
        vehicle.mileage = mileage

    ro = RepairOrder(
        customer_id=customer.id,
        vehicle_id=vehicle.id,
        status="waiting_approval",
        concern=data.get("complaint", ""),
        tech_notes=f"Estimate tool, {data.get('rate_type', 'shop')} rate. Parts prices unverified. AI notes: {data.get('notes', '')}",
        public_token=secrets.token_urlsafe(16),
        mileage_in=mileage,
    )
    db.add(ro)
    db.flush()

    if not data.get("needs_inspection"):
        db.add(LineItem(
            repair_order_id=ro.id,
            description=f"Labor — {data.get('summary', data.get('complaint'))}",
            item_type="labor",
            quantity=float(data.get("labor_hours", 0) or 0),
            unit_price=float(data.get("labor_rate") or pricing.rate_for(data.get("rate_type", "shop"))),
        ))
        parts_mid = (
            float(data.get("parts_low", 0) or 0) + float(data.get("parts_high", 0) or 0)
        ) / 2
        if parts_mid > 0:
            db.add(LineItem(
                repair_order_id=ro.id,
                description="Parts (unverified estimate, confirm price before sending)",
                item_type="part",
                quantity=1,
                unit_price=parts_mid,
            ))

    db.commit()
    db.refresh(ro)

    return HTMLResponse(f"""
        <div class="bg-green-900 bg-opacity-30 border border-green-700 rounded p-3 flex items-center justify-between">
          <span class="text-green-300 text-sm font-semibold">✓ Draft RO #{ro.id} created</span>
          <a href="/ro/{ro.id}" class="btn-primary text-xs">Open RO →</a>
        </div>
    """)


@router.post("/pdf")
async def download_pdf(
    request: Request,
    db: Session = Depends(get_db),
    estimate_json: str = Form(...),
):
    """Generate and return a PDF estimate."""
    # Signed-in staff only: anyone else could print official-looking Imperial estimates.
    try:
        get_current_user(request, db)
    except HTTPException:
        return RedirectResponse("/login", status_code=302)
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.units import inch
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle

    def _pdf_para(value, style):
        """Escape special chars and turn real line breaks into <br/> tags so
        multi-line AI text (notes, summaries, long concerns) doesn't get
        collapsed onto one run-on line, and wraps instead of overlapping."""
        safe = xml_escape(str(value or "")).replace("\r\n", "\n").replace("\n", "<br/>")
        return Paragraph(safe, style)

    data = json.loads(estimate_json)
    buf = io.BytesIO()

    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        topMargin=0.75 * inch,
        bottomMargin=0.75 * inch,
        leftMargin=inch,
        rightMargin=inch,
    )

    styles = getSampleStyleSheet()
    dark = colors.HexColor("#1a0a2e")
    gold = colors.HexColor("#d4a853")
    grey = colors.HexColor("#57534e")
    light = colors.HexColor("#e8e0d5")

    title_style = ParagraphStyle("title", parent=styles["Heading1"], textColor=dark, fontSize=20, leading=24, spaceAfter=2)
    sub_style = ParagraphStyle("sub", parent=styles["Normal"], textColor=grey, fontSize=10, leading=13, spaceAfter=12)
    label_style = ParagraphStyle("label", parent=styles["Normal"], textColor=grey, fontSize=8, leading=10, spaceAfter=2)
    value_style = ParagraphStyle("value", parent=styles["Normal"], textColor=dark, fontSize=11, leading=15, spaceAfter=8)
    note_style = ParagraphStyle("note", parent=styles["Normal"], textColor=grey, fontSize=9, leading=13, spaceAfter=6)
    cell_style = ParagraphStyle("cell", parent=styles["Normal"], textColor=dark, fontSize=9, leading=12)

    # Shop time, not Railway's UTC clock (which reads tomorrow after 5 PM in Phoenix).
    today = datetime.now(ZoneInfo("America/Phoenix")).date().strftime("%B %d, %Y")
    name = data.get("name", "Customer")
    year = data.get("year", "")
    make = data.get("make", "")
    model_name = data.get("model", "")
    engine = data.get("engine", "")
    mileage = int(data.get("mileage", 0) or 0)
    complaint = data.get("complaint", "")
    summary = data.get("summary", complaint)
    needs_inspection = data.get("needs_inspection", False)

    story = []

    # Header
    story.append(Paragraph("Imperial Auto Care", title_style))
    story.append(Paragraph("Full-Service Auto Repair - Diesel, Fleet &amp; Everyday Vehicles - Phoenix, AZ", sub_style))
    story.append(Spacer(1, 0.1 * inch))

    # Info table
    info_data = [
        ["Date", today, "Customer", name],
        ["Vehicle", f"{year} {make} {model_name}", "Engine", engine],
        ["Mileage", f"{mileage:,} mi", "Concern", _pdf_para(complaint, cell_style)],
    ]
    info_table = Table(info_data, colWidths=[1.1 * inch, 2.5 * inch, 1 * inch, 2 * inch])
    info_table.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor("#57534e")),
        ("TEXTCOLOR", (2, 0), (2, -1), colors.HexColor("#57534e")),
        ("TEXTCOLOR", (1, 0), (1, -1), dark),
        ("TEXTCOLOR", (3, 0), (3, -1), dark),
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTNAME", (2, 0), (2, -1), "Helvetica-Bold"),
        ("ROWBACKGROUNDS", (0, 0), (-1, -1), [colors.HexColor("#f5f0ea"), colors.white]),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.append(info_table)
    story.append(Spacer(1, 0.25 * inch))

    # Job summary
    story.append(Paragraph("JOB SUMMARY", label_style))
    story.append(_pdf_para(summary, value_style))
    story.append(Spacer(1, 0.1 * inch))

    # Estimate table
    if needs_inspection:
        story.append(Paragraph(
            "⚠ An in-person inspection is required before a firm estimate can be provided.",
            note_style,
        ))
    else:
        lh = data.get("labor_hours", 0)
        lr = data.get("labor_rate", 150)
        lt = data.get("labor_total", 0)
        pl = data.get("parts_low", 0)
        ph = data.get("parts_high", 0)
        tl = data.get("total_low", 0)
        th = data.get("total_high", 0)

        est_data = [
            ["Description", "Qty", "Rate", "Amount"],
            [_pdf_para(f"Labor — {summary}", cell_style), f"{lh} hrs", f"${lr}/hr", f"${lt:,.0f}"],
            ["Parts & Materials (estimate)", "", "", f"${pl:,.0f} – ${ph:,.0f}"],
            ["", "", "TOTAL ESTIMATE", f"${tl:,.0f} – ${th:,.0f}"],
        ]
        est_table = Table(est_data, colWidths=[3.5 * inch, 0.8 * inch, 1.2 * inch, 1.2 * inch])
        est_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), dark),
            ("TEXTCOLOR", (0, 0), (-1, 0), gold),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.HexColor("#f5f0ea"), colors.white]),
            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f0ebe0")),
            ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ]))
        story.append(est_table)

    story.append(Spacer(1, 0.2 * inch))

    # Notes
    if data.get("notes"):
        story.append(Paragraph("NOTES & RECOMMENDATIONS", label_style))
        story.append(_pdf_para(data["notes"], note_style))
        story.append(Spacer(1, 0.1 * inch))

    # Footer disclaimer
    story.append(Spacer(1, 0.3 * inch))
    story.append(Paragraph(
        "This is an estimate only. Final pricing may vary based on actual parts and labor required. "
        "Prices valid for 30 days. All work performed by ASE-certified technicians.",
        ParagraphStyle("footer", parent=styles["Normal"], textColor=grey, fontSize=8),
    ))

    doc.build(story)
    buf.seek(0)

    filename = f"estimate_{name.replace(' ', '_')}_{today.replace(' ', '_')}.pdf"
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
