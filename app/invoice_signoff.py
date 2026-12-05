"""Customer sign-off on an invoice: statements the shop writes (how the total was agreed, what was done at
no charge, anything the customer chose against advice), which the customer reads, agrees to and signs on
the website. The signature is stored with the time, the IP address and the browser it came from, and a copy
of the exact statements and total they signed, so the shop keeps no paper.

Production migration: migrations/20261205_invoice_signoffs.sql (not auto-applied; needs the owner's yes).
"""
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, String, Text

from app.database import Base


class InvoiceSignoff(Base):
    __tablename__ = "invoice_signoffs"
    id = Column(Integer, primary_key=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False, index=True)
    reference = Column(String(40))        # the invoice number the customer knows, e.g. QuickBooks 1030
    statements = Column(Text, nullable=False)  # one statement per line, written by the shop
    receipt_note = Column(Text)            # printed on the receipt, e.g. "no warranty on the push-button"
    created_by = Column(String(64))
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    signed_name = Column(String(128))
    signature_data = Column(Text)          # base64 PNG data URL from the signature pad
    signed_at = Column(DateTime(timezone=True))
    signed_ip = Column(String(64))
    signed_user_agent = Column(String(300))
    signed_statements = Column(Text)       # exactly what they agreed to
    signed_total = Column(Float)           # the invoice total on the screen when they signed


def statement_lines(text: str | None) -> list[str]:
    return [s.strip() for s in (text or "").splitlines() if s.strip()]


def for_invoice(db, invoice) -> InvoiceSignoff | None:
    """The sign-off on this invoice: the signed one if any, else the latest one written."""
    rows = (db.query(InvoiceSignoff).filter(InvoiceSignoff.invoice_id == invoice.id)
            .order_by(InvoiceSignoff.id.desc()).all())
    signed = [r for r in rows if r.signed_at]
    return signed[0] if signed else (rows[0] if rows else None)


def label(invoice, signoff) -> str:
    return f"Invoice {signoff.reference}" if signoff and signoff.reference else f"Invoice #{invoice.id}"


def client_ip(request) -> str:
    """The customer's address as Railway's edge saw it (its own hop is the last X-Forwarded-For entry)."""
    forwarded = request.headers.get("x-forwarded-for", "")
    ip = forwarded.split(",")[-1].strip() if forwarded else ""
    return (ip or (request.client.host if request.client else "unknown"))[:64]


def record(signoff, invoice, request, name: str, signature: str) -> None:
    signoff.signed_name = name[:128]
    signoff.signature_data = signature
    signoff.signed_at = datetime.now(timezone.utc)
    signoff.signed_ip = client_ip(request)
    signoff.signed_user_agent = (request.headers.get("user-agent") or "")[:300]
    signoff.signed_statements = signoff.statements
    signoff.signed_total = round(invoice.total or 0, 2)


def paid_in_full(invoice) -> bool:
    """Paid when the shop marked it paid (money can come in outside the dashboard) or payments cover it."""
    if invoice.status == "void":
        return False
    return invoice.status == "paid" or (invoice.paid_total > 0 and invoice.balance <= 0)


def amounts(invoice) -> tuple[float, float]:
    """(paid, balance due) as the customer sees them. An invoice the shop marked paid owes nothing."""
    if paid_in_full(invoice):
        owed = round((invoice.total or 0) - (invoice.waived_amount or 0), 2)
        return max(invoice.paid_total, owed), 0.0
    return invoice.paid_total, max(invoice.balance, 0.0)


def status_card(db, ro) -> dict | None:
    """The newest sent or paid invoice on a job, as the customer's status page shows it."""
    invoices = [i for i in ro.invoices if i.status in ("sent", "paid")]
    if not invoices:
        return None
    inv = max(invoices, key=lambda i: i.id)
    signoff = for_invoice(db, inv)
    signed_at = signoff.signed_at if signoff else inv.customer_signed_at
    return {"invoice": inv, "label": label(inv, signoff), "signoff": signoff, "signed": bool(signed_at),
            "signed_by": (signoff.signed_name if signoff and signoff.signed_at else inv.customer_approved_by),
            "paid_in_full": paid_in_full(inv), "paid": amounts(inv)[0], "balance": amounts(inv)[1]}
