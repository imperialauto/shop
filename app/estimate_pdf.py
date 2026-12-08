"""A job's estimate as numbers (totals) and as a printable PDF.

Read only: nothing here writes to the database or contacts anyone. Used by the job page's
Print estimate button (/ro/{id}/estimate.pdf) and the assistant's estimate tools.

Lines follow the dashboard's own conventions (notes/estimate-process.md):
* one line per part, labor and shop supplies;
* $0 misc lines for diagnostic findings and the diagnostic credit;
* add-ons are lines whose description starts with "OPTIONAL", shown in their own section;
* declined lines are listed but never counted;
* discounts (item type "discount", a negative untaxed line) show as money off the recommended repair.
Tax is the dashboard's parts-only rate, the same one invoices and deposit texts use.
"""
import io
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from xml.sax.saxutils import escape

from app.models import RepairOrder

SHOP_NAME = "Imperial Auto Care LLC"
SHOP_ADDRESS = "7915 N Glen Harbor Blvd, Suite 508, Glendale, AZ 85307"
SHOP_CONTACT = "480-914-4144 · imperialautophx.com"
VALID_DAYS = 14
DEPOSIT_SHARE = 0.5
PURPLE = "#2D0245"
GOLD = "#CBB06B"
TERMS = (
    f"This estimate is valid for {VALID_DAYS} days from the date above.",
    "A 50% deposit is required before work begins.",
    "Additional work found during repair will be quoted before it is performed.",
    "Storage fees begin 3 days after notice that the vehicle is complete.",
    "Payment accepted: Zelle or cash. Snap Finance is available if you would like to make payments.",
)


def tax_rate() -> float:
    from app.routes.invoices import SHOP_TAX_RATE  # late import: invoices imports the app's routers
    return SHOP_TAX_RATE


def plain_name(line) -> str:
    """A line as the customer reads it: without the shop's OPTIONAL prefix."""
    text = (line.description or "").strip()
    if text.upper().startswith("OPTIONAL"):
        text = text[len("OPTIONAL"):].lstrip(" :,-\u2013\u2014").strip() or text
    return text


def is_optional(line) -> bool:
    """An add-on the customer hasn't said yes to yet. Once they approve it, it is part of the job
    (found Dec 4: an approved add-on stayed under "Recommended next" and out of the total)."""
    return (line.description or "").lstrip().upper().startswith("OPTIONAL") and line.approval != "approved"


class _Share:
    """The part of the automatic shop supplies line that belongs to some of the job's labor."""

    def __init__(self, line, amount: float):
        self._line, self.quantity, self.unit_price, self.total = line, 1.0, amount, amount

    def __getattr__(self, name):
        return getattr(self._line, name)


def _labor(lines) -> float:
    return sum((li.quantity or 0) * (li.unit_price or 0) for li in lines if li.item_type == "labor")


def supplies_share(lines, counted, amount: float | None = None) -> list:
    """These lines with the automatic shop supplies line priced at 8% of their own labor only.

    The supplies line follows all the labor on the job, add-ons included, so before this the
    recommended total charged supplies on add-ons the customer hadn't taken (found Dec 4: $56.40
    of supplies on a $225 job with a $480 add-on). The line's amount is split by labor dollars, so
    the parts always add back up to the line. amount sets the share outright (the rest of a split)."""
    from app import shop_supplies
    autos = [li for li in counted if shop_supplies.is_auto(li)]
    everything = _labor(counted)
    if not autos or everything <= 0:
        return list(lines)
    rest = [li for li in lines if not shop_supplies.is_auto(li)]
    line = autos[0]
    if amount is None:
        amount = round((line.total or 0) * _labor(rest) / everything, 2)
    return rest + ([_Share(line, amount)] if amount else [])


def _sums(lines) -> dict:
    from app import money_rules
    parts = sum(li.total for li in lines if li.item_type == "part")
    labor = sum(li.total for li in lines if li.item_type == "labor")
    discount = sum(li.total for li in lines if li.item_type == "discount")
    other = sum(li.total for li in lines if li.item_type not in ("part", "labor", "discount"))
    tax = money_rules.tax_on(lines)  # parts only, and not parts marked no tax
    return {"parts": round(parts, 2), "labor": round(labor, 2),
            "labor_hours": round(sum(li.quantity for li in lines if li.item_type == "labor"), 2),
            "other": round(other, 2), "discount": round(discount, 2), "tax": tax,
            "total": round(parts + labor + other + discount + tax, 2), "lines": len(lines)}


def totals(ro: RepairOrder) -> dict:
    """Recommended work, optional add-ons and the grand total. Declined lines are left out.

    With OPTION 1 / OPTION 2 lines, the customer takes one option, so only one is counted in the
    total and the deposit: the approved one, or the cheapest before they choose. "options" gives
    each option's own total and deposit."""
    from app import approval_options, money_rules
    split = lines(ro)
    counted, main_lines = split["counted"], split["main_all"]
    main = _sums(split["main"] + split["notes"])
    optional = _sums(split["optional"])
    options = []
    for g in approval_options.groups(main_lines):
        mine = [li for li in main_lines if approval_options.group_of(li.description) in (None, g["number"])]
        total = _sums(supplies_share(mine, counted))["total"]
        options.append({"number": g["number"], "name": g["name"], "total": total,
                        "deposit": round(total * DEPOSIT_SHARE, 2)})
    return {"tax_rate": tax_rate(), "recommended": main, "optional": optional,
            "total_with_options": round(main["total"] + optional["total"], 2),
            "deposit": round(main["total"] * DEPOSIT_SHARE, 2), "options": options,
            "counted_option": money_rules.option_choice(main_lines),
            "declined": sum(1 for li in ro.line_items if li.approval == "declined")}


def lines(ro: RepairOrder) -> dict:
    """The job's lines as the customer sees them: notes ($0 misc), the recommended repair (one option),
    add-ons not yet approved, and declined lines, with shop supplies split between repair and add-ons."""
    from app import money_rules
    counted = [li for li in ro.line_items if li.approval != "declined"]
    main_all = [li for li in counted if li.item_type == "discount" or not is_optional(li)]
    notes = [li for li in main_all if li.item_type == "misc" and not li.unit_price]
    main = supplies_share([li for li in money_rules.one_option(main_all) if li not in notes], counted)
    optional = [li for li in counted if li.item_type != "discount" and is_optional(li)]
    from app import shop_supplies
    auto = next((li for li in counted if shop_supplies.is_auto(li)), None)
    if auto is not None and optional and _labor(counted) > 0:
        # The add-ons carry the rest of the line when the job has no options, so the two add up exactly.
        if money_rules.option_choice(main_all) is None:
            used = sum(li.total for li in main if isinstance(li, _Share))
            optional = supplies_share(optional, counted, round((auto.total or 0) - used, 2))
        else:
            optional = supplies_share(optional, counted)
    share = next((li for li in main if isinstance(li, _Share)), None)
    listed = []
    for li in main_all:
        if li in notes:
            continue
        if shop_supplies.is_auto(li) and _labor(counted) > 0:
            if share is not None:
                listed.append(share)
            continue
        listed.append(li)
    return {"counted": counted, "main_all": main_all, "notes": notes, "main": main, "listed": listed,
            "optional": optional,
            "declined": [li for li in ro.line_items if li.approval == "declined"]}


def filename(ro: RepairOrder) -> str:
    c = ro.customer
    last = "".join(ch for ch in ((c.last_name or c.first_name or "") if c else "") if ch.isalnum())
    return f"Estimate_RO{ro.id}" + (f"_{last}" if last else "") + ".pdf"


def _money(value: float) -> str:
    return f"-${-value:,.2f}" if value < 0 else f"${value:,.2f}"


def _qty(line) -> str:
    q = line.quantity or 0
    text = f"{q:g}"
    if line.item_type == "labor":
        return f"{text} hr" if q == 1 else f"{text} hrs"
    return text


def build(ro: RepairOrder, today: date | None = None, kind: str = "estimate", bill: dict | None = None,
          report: dict | None = None) -> bytes:
    """The estimate as a one- or two-page letter PDF, in the shop's purple and gold.

    kind="invoice" (the customer link, once the job is finished) titles it INVOICE, drops the validity date and
    deposit terms, and adds paid and balance from bill (app/customer_links.bill).

    report (app/job_report.for_pdf) adds the repair report: the tech notes, test results and next steps the shop
    switched on for the customer. Photos stay on the customer's link."""
    invoice = kind == "invoice"
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    today = today or datetime.now(ZoneInfo("America/Phoenix")).date()
    purple, gold = colors.HexColor(PURPLE), colors.HexColor(GOLD)
    grey, shade = colors.HexColor("#57534e"), colors.HexColor("#f5f0ea")
    base = getSampleStyleSheet()["Normal"]
    s = {
        "shop": ParagraphStyle("shop", parent=base, fontName="Helvetica-Bold", fontSize=15, leading=18, textColor=purple),
        "small": ParagraphStyle("small", parent=base, fontSize=8.5, leading=11, textColor=grey),
        "title": ParagraphStyle("title", parent=base, fontName="Helvetica-Bold", fontSize=18, leading=22,
                                textColor=purple, alignment=TA_RIGHT),
        "right": ParagraphStyle("right", parent=base, fontSize=8.5, leading=11, textColor=grey, alignment=TA_RIGHT),
        "label": ParagraphStyle("label", parent=base, fontName="Helvetica-Bold", fontSize=8, leading=10,
                                textColor=gold, spaceAfter=2),
        "body": ParagraphStyle("body", parent=base, fontSize=9.5, leading=12.5, textColor=colors.black),
        "cell": ParagraphStyle("cell", parent=base, fontSize=8.5, leading=11),
        "struck": ParagraphStyle("struck", parent=base, fontSize=8.5, leading=11, textColor=grey),
    }

    def para(text, style="body"):
        return Paragraph(escape(str(text or "")).replace("\r\n", "\n").replace("\n", "<br/>"), s[style])

    width = 7 * inch
    story = []
    head = Table([[[para(SHOP_NAME, "shop"), para(SHOP_ADDRESS, "small"), para(SHOP_CONTACT, "small")],
                   [Paragraph("INVOICE" if invoice else "ESTIMATE", s["title"]),
                    para(f"Repair order #{ro.id} · PO {ro.po_number}", "right"),
                    para(f"Date: {today:%B %d, %Y}" if invoice else
                         f"Date: {today:%B %d, %Y} · Valid until {today + timedelta(days=VALID_DAYS):%B %d, %Y}",
                         "right")]]],
                 colWidths=[width * 0.55, width * 0.45])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                              ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                              ("LINEBELOW", (0, 0), (-1, 0), 1.5, gold), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    story += [head, Spacer(1, 10)]

    c, v = ro.customer, ro.vehicle
    who = [para(" ".join(p for p in ((c.first_name, c.last_name) if c else ()) if p) or "Customer")]
    if c and c.phone:
        who.append(para(c.phone))
    car = [para(" ".join(str(p) for p in (v.year, v.make, v.model, v.trim) if p) if v else "Vehicle")]
    if v:
        detail = " · ".join(p for p in (v.engine, f"VIN {v.vin}" if v.vin else None,
                                        f"Plate {v.license_plate}" if v.license_plate else None) if p)
        if detail:
            car.append(para(detail, "small"))
    if ro.mileage_in:
        car.append(para(f"Mileage in: {ro.mileage_in:,}", "small"))
    info = Table([[para("CUSTOMER", "label"), para("VEHICLE", "label")], [who, car]],
                 colWidths=[width * 0.5, width * 0.5])
    info.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story += [info, Spacer(1, 8)]
    if ro.concern:
        story += [para("CUSTOMER CONCERN", "label"), para(ro.concern), Spacer(1, 8)]

    sums = totals(ro)
    split = lines(ro)
    notes, main, optional, declined = split["notes"], split["listed"], split["optional"], split["declined"]

    from app import customer_links
    for li in notes:  # $0 note lines: findings, diagnostic credit; never the shop's own working notes
        if customer_links.shop_only(li):
            continue
        story += [para(li.description), Spacer(1, 4)]

    def item_table(lines, money_rows, strike=False, plain=False):
        rows = [["Description", "Qty", "Unit", "Amount"]]
        for li in lines:
            # Under an add-ons heading the shop's OPTIONAL prefix only repeats the heading (Dec 5).
            name = plain_name(li) if plain else li.description
            name = customer_links.strip_shop_asides(name)  # no "(budget; ...)" working notes (Dec 5)
            rows.append([para(name, "struck" if strike else "cell"), _qty(li), _money(li.unit_price),
                         "declined" if strike else _money(li.total)])
        first_total = len(rows)
        rows += money_rows
        t = Table(rows, colWidths=[width * 0.6, width * 0.12, width * 0.13, width * 0.15], repeatRows=1)
        style = [("BACKGROUND", (0, 0), (-1, 0), purple), ("TEXTCOLOR", (0, 0), (-1, 0), gold),
                 ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                 ("ALIGN", (1, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                 ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]
        if len(lines):
            style.append(("ROWBACKGROUNDS", (0, 1), (-1, first_total - 1), [shade, colors.white]))
        if money_rows:
            style += [("LINEABOVE", (0, first_total), (-1, first_total), 0.75, gold),
                      ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold")]
            for r in range(first_total, len(rows)):
                style.append(("SPAN", (0, r), (2, r)))
                style.append(("ALIGN", (0, r), (0, r), "RIGHT"))
        t.setStyle(TableStyle(style))
        return t

    def money_rows(part, label):
        rows = []
        if part["parts"]:
            rows.append(["Parts subtotal", "", "", _money(part["parts"])])
        if part["labor"]:
            rows.append([f"Labor subtotal ({part['labor_hours']:g} hrs)", "", "", _money(part["labor"])])
        if part["other"]:
            rows.append(["Shop supplies and other", "", "", _money(part["other"])])
        if part["discount"]:
            rows.append(["Discount", "", "", _money(part["discount"])])
        if part["tax"]:
            rows.append([f"Tax {sums['tax_rate'] * 100:g}% (parts only)", "", "", _money(part["tax"])])
        rows.append([label, "", "", _money(part["total"])])
        return rows

    if sums["options"]:
        main_label = f"RECOMMENDED REPAIR TOTAL WITH OPTION {sums['counted_option']}"
    else:
        main_label = "RECOMMENDED REPAIR TOTAL"
    if invoice and bill is not None:
        main = bill["lines"]
        paid_rows = [["TOTAL", "", "", _money(bill["total"])]]
        if bill["paid"]:
            paid_rows.append(["Paid", "", "", _money(-bill["paid"])])
        if bill["waived"]:
            paid_rows.append(["Taken off by the shop", "", "", _money(-bill["waived"])])
        paid_rows.append(["BALANCE DUE", "", "", _money(bill["balance"])])
        rows = money_rows(sums["recommended"], "TOTAL")[:-1] + paid_rows
        story += [para("WORK DONE", "label"), item_table(main, rows), Spacer(1, 10)]
    else:
        story += [para("RECOMMENDED REPAIR", "label"),
                  item_table(main, money_rows(sums["recommended"], main_label)), Spacer(1, 10)]
    if sums["options"]:  # alternatives: the customer picks one, so each gets its own total
        rows = [[f"OPTION {o['number']}" + (f" ({o['name']})" if o["name"] else ""),
                 _money(o["total"]), _money(o["deposit"])] for o in sums["options"]]
        pick = Table([["Pick one option", "Total", "50% deposit"]] + rows,
                     colWidths=[width * 0.6, width * 0.2, width * 0.2])
        pick.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), purple), ("TEXTCOLOR", (0, 0), (-1, 0), gold),
                                  ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                                  ("ALIGN", (1, 0), (-1, -1), "RIGHT")]))
        story += [para("OPTIONS (each total includes the items that go with every option)", "label"),
                  pick, Spacer(1, 10)]
    if optional:
        grand = Table([["TOTAL WITH ALL ADD-ONS", _money(sums["total_with_options"])]],
                      colWidths=[width * 0.85, width * 0.15])
        grand.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "RIGHT"), ("FONTNAME", (0, 0), (-1, -1), "Helvetica-Bold"),
                                   ("FONTSIZE", (0, 0), (-1, -1), 9), ("LINEABOVE", (0, 0), (-1, 0), 1.5, purple)]))
        if invoice:
            story += [para("RECOMMENDED NEXT (not done, not billed)", "label"),
                      item_table(optional, money_rows(sums["optional"], "RECOMMENDED NEXT TOTAL"), plain=True), Spacer(1, 10)]
        else:
            story += [para("OPTIONAL ADD-ONS (approve or decline each one)", "label"),
                      item_table(optional, money_rows(sums["optional"], "OPTIONAL ADD-ONS TOTAL"), plain=True), Spacer(1, 4),
                      grand, Spacer(1, 10)]
    if declined and not invoice:
        story += [para("DECLINED", "label"), item_table(declined, [], strike=True), Spacer(1, 10)]
    if report and (report.get("notes") or report.get("tests") or report.get("next")):
        part = [para("REPAIR REPORT", "label")]
        if report.get("notes"):
            part.append(para("From your technician", "small"))
            part += [para("\u2022 " + n) for n in report["notes"]]
        if report.get("tests"):
            part.append(para("Test results", "small"))
            for name, reading, result in report["tests"]:
                bits = [b for b in (reading, result) if b]
                part.append(para("\u2022 " + name + (": " + ", ".join(bits) if bits else "")))
        if report.get("next"):
            part.append(para("What's next for your car", "small"))
            part += [para("\u2022 " + n) for n in report["next"]]
        part += [para("Photos from your repair are on your online link.", "small"), Spacer(1, 10)]
        story += part

    terms = [para("TERMS", "label")]
    for line in (TERMS[-1:] if invoice else TERMS):
        if line.startswith("A 50% deposit") and sums["deposit"] > 0:
            line = f"A 50% deposit is required before work begins: {_money(sums['deposit'])} for the recommended repair."
            if sums["options"]:
                line = "A 50% deposit of the option you pick is required before work begins (see Options)."
        terms.append(para(line, "small"))
    terms += [Spacer(1, 10), para("Thank you for choosing Imperial Auto Care", "small")]
    story.append(KeepTogether(terms))

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, topMargin=0.6 * inch, bottomMargin=0.6 * inch,
                            leftMargin=0.75 * inch, rightMargin=0.75 * inch,
                            title=f"{'Invoice' if invoice else 'Estimate'}, repair order #{ro.id}", author=SHOP_NAME)
    doc.build(story)
    return buf.getvalue()
