"""PDFs the customer downloads from their invoice page: the signed sign-off and the paid receipt.

Read only: built from the invoice, its payments and its sign-off, and nothing is saved or sent.
"""
import base64
import io
from zoneinfo import ZoneInfo
from xml.sax.saxutils import escape

from app import invoice_signoff
from app.estimate_pdf import GOLD, PURPLE, SHOP_ADDRESS, SHOP_CONTACT, SHOP_NAME

PHOENIX = ZoneInfo("America/Phoenix")


def _when(dt) -> str:
    if dt is None:
        return ""
    from datetime import timezone
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(PHOENIX).strftime("%b %d, %Y %I:%M %p Arizona time").replace(" 0", " ")


def _method(m) -> str:
    from app.routes.invoices import METHOD_LABELS
    label = METHOD_LABELS.get((m or "").lower(), (m or "").title())
    return "Other" if label.startswith("Other") else label


def _day(dt) -> str:
    return " ".join(_when(dt).split(" ")[:3])


def _money(x) -> str:
    x = round(x or 0, 2)
    return f"-${abs(x):,.2f}" if x < 0 else f"${x:,.2f}"


def _doc(story_fn) -> bytes:
    from reportlab.lib.pagesizes import letter
    from reportlab.platypus import SimpleDocTemplate
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=48, rightMargin=48, topMargin=42, bottomMargin=42,
                            title="Imperial Auto Care", author=SHOP_NAME, pageCompression=0)
    doc.build(story_fn())
    return buf.getvalue()


def _styles():
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    base = getSampleStyleSheet()
    return {
        "shop": ParagraphStyle("shop", parent=base["Title"], fontSize=18, textColor=colors.HexColor(PURPLE), alignment=0, spaceAfter=2),
        "small": ParagraphStyle("small", parent=base["Normal"], fontSize=9, textColor=colors.HexColor("#555555")),
        "h": ParagraphStyle("h", parent=base["Heading2"], fontSize=14, textColor=colors.HexColor(PURPLE), spaceBefore=12, spaceAfter=6),
        "p": ParagraphStyle("p", parent=base["Normal"], fontSize=10, leading=14),
        "li": ParagraphStyle("li", parent=base["Normal"], fontSize=10, leading=14, leftIndent=14, spaceAfter=5),
    }


def _header(st):
    from reportlab.lib import colors
    from reportlab.platypus import HRFlowable, Paragraph
    return [Paragraph(escape(SHOP_NAME), st["shop"]), Paragraph(escape(f"{SHOP_ADDRESS} | {SHOP_CONTACT}"), st["small"]),
            HRFlowable(width="100%", thickness=2, color=colors.HexColor(GOLD), spaceBefore=6, spaceAfter=8)]


def _facts(invoice, signoff):
    ro = invoice.repair_order
    c, v = ro.customer, ro.vehicle
    ref = f"{invoice_signoff.label(invoice, signoff)} (RO {ro.id}{', PO ' + ro.po_number if ro.po_number else ''})"
    return [("Customer", f"{c.first_name or ''} {c.last_name or ''}".strip() if c else ""),
            ("Vehicle", v.label if v else ""), ("Invoice", ref)]


def _table(rows, widths, money_cols=(), bold_last=False):
    from reportlab.lib import colors
    from reportlab.platypus import Table, TableStyle
    t = Table(rows, colWidths=widths)
    style = [("FONTSIZE", (0, 0), (-1, -1), 10), ("VALIGN", (0, 0), (-1, -1), "TOP"),
             ("BOTTOMPADDING", (0, 0), (-1, -1), 4), ("TOPPADDING", (0, 0), (-1, -1), 4)]
    for col in money_cols:
        style.append(("ALIGN", (col, 0), (col, -1), "RIGHT"))
    if bold_last:
        style += [("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("LINEABOVE", (0, -1), (-1, -1), 1, colors.HexColor(PURPLE))]
    t.setStyle(TableStyle(style))
    return t


def _lines(invoice):
    from reportlab.platypus import Paragraph
    st = _styles()
    rows = [["Description", "Amount"]]
    for li in invoice.repair_order.line_items:
        if li.billable:
            amount = "No charge" if li.item_type != "discount" and round(li.total or 0, 2) == 0 else _money(li.total)
            rows.append([Paragraph(escape(li.description or ""), st["p"]), amount])
    rows += [["Subtotal", _money(invoice.subtotal)], ["Sales tax (on parts)", _money(invoice.tax_amount)],
             ["Invoice total", _money(invoice.total)]]
    return _table(rows, [400, 110], money_cols=(1,), bold_last=True)


def signed_pdf(invoice, signoff) -> bytes:
    """The sign-off as signed: invoice lines and total, each statement, the signature and its record."""
    from reportlab.platypus import Image, Paragraph, Spacer
    st = _styles()

    def story():
        out = _header(st) + [Paragraph("Customer acknowledgment and payment authorization", st["h"])]
        out.append(_table([[k, v] for k, v in _facts(invoice, signoff)], [90, 420]))
        out += [Spacer(1, 8), _lines(invoice), Paragraph("What I agreed to", st["h"])]
        for n, s in enumerate(invoice_signoff.statement_lines(signoff.signed_statements or signoff.statements), 1):
            out.append(Paragraph(f"{n}. {escape(s)}", st["li"]))
        out.append(Paragraph("Signed on the Imperial Auto Care website", st["h"]))
        data = signoff.signature_data or ""
        if data.startswith("data:image/png;base64,"):
            try:
                img = Image(io.BytesIO(base64.b64decode(data.split(",", 1)[1])), width=220, height=70, kind="proportional")
                img.hAlign = "LEFT"
                out.append(img)
            except Exception:  # noqa: BLE001  a damaged image still leaves the written record below
                out.append(Paragraph("(signature image could not be shown)", st["small"]))
        out.append(_table([["Signed by", signoff.signed_name or ""], ["Signed at", _when(signoff.signed_at)],
                           ["Total when signed", _money(signoff.signed_total)], ["From IP address", signoff.signed_ip or ""],
                           ["Device", Paragraph(escape(signoff.signed_user_agent or ""), st["small"])]], [110, 400]))
        return out
    return _doc(story)


def receipt_pdf(invoice, signoff) -> bytes:
    """The paid receipt: total, every payment recorded, balance, and the shop's receipt note."""
    from reportlab.platypus import Paragraph, Spacer
    st = _styles()

    def story():
        out = _header(st) + [Paragraph("Payment receipt", st["h"])]
        out.append(_table([[k, v] for k, v in _facts(invoice, signoff)], [90, 420]))
        out += [Spacer(1, 8), _lines(invoice), Paragraph("Payments", st["h"])]
        rows = [["Date", "Method", "Reference", "Amount"]]
        for p in sorted(invoice.payments, key=lambda p: p.paid_at or invoice.created_at):
            rows.append([_day(p.paid_at),
                         _method(p.method), (p.reference or "")[:40], _money(p.amount)])
        paid, balance = invoice_signoff.amounts(invoice)
        if len(rows) == 1:
            rows.append(["", "Marked paid by the shop", "", _money(paid)])
        out.append(_table(rows, [100, 120, 180, 110], money_cols=(3,)))
        summary = [["Invoice total", _money(invoice.total)], ["Amount paid", _money(paid)]]
        if invoice.waived_amount:
            summary.append(["Discount", _money(-invoice.waived_amount)])
        summary.append(["Balance due", _money(balance)])
        out += [Spacer(1, 6), _table(summary, [400, 110], money_cols=(1,), bold_last=True), Spacer(1, 10),
                Paragraph(f"<b>PAID IN FULL</b> for {escape(invoice_signoff.label(invoice, signoff))}. No balance remains.", st["p"])]
        if signoff and signoff.signed_at:
            out.append(Paragraph(escape(f"Sign-off signed on the website by {signoff.signed_name}, {_when(signoff.signed_at)}."), st["small"]))
        if signoff and signoff.receipt_note:
            out += [Spacer(1, 6), Paragraph(escape(signoff.receipt_note), st["p"])]
        out += [Spacer(1, 10), Paragraph("Thank you for your business.", st["p"])]
        return out
    return _doc(story)
