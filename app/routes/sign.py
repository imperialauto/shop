from fastapi import APIRouter, Request, Depends, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from app.templating import Jinja2Templates
from sqlalchemy.orm import Session
from app.database import get_db
from app.models import RepairOrder, Invoice
from datetime import datetime, timezone

from app import money_rules, invoice_signoff, tenancy
from app import line_changes, approval_links, approval_jobs, approval_options, deposit_requests, next_visit, referrals, website_alerts
import os
import secrets
from app.security_controls import link_expired

router = APIRouter()
# Customer pages reached by a private link: never cached or indexed.
PRIVATE_PAGE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}
templates = Jinja2Templates(
    directory=os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates")
)


def _shop_details(record) -> dict:
    """The name and phone of the shop the job belongs to. A customer's link has no signed-in shop."""
    from app.public_site import business_for
    return business_for(getattr(record, "shop_id", None))


def _link_order(db: Session, token: str):
    """The job behind a private link, whichever shop it belongs to: the link itself is the access."""
    with tenancy.all_shops():
        ro = db.query(RepairOrder).filter(RepairOrder.public_token == token).first() if token else None
    if not ro or link_expired(ro):
        raise HTTPException(status_code=404, detail="Not found")
    return ro


def _link_invoice(db: Session, invoice_id: int, token: str):
    with tenancy.all_shops():
        invoice = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if (
        not invoice
        or invoice.status not in ("sent", "paid")
        or len(token) < 16
        or not invoice.repair_order.public_token
        or not secrets.compare_digest(invoice.repair_order.public_token, token)
        or link_expired(invoice.repair_order)
    ):
        raise HTTPException(status_code=404, detail="Not found")
    return invoice


def _terms_text(ro) -> str:
    """The job's own shop's terms (Imperial's Security settings, or what another shop saved). Empty: none."""
    from app import shop_settings
    return shop_settings.approval_terms(getattr(ro, "shop_id", None))


# ── Estimate / RO approval signing ─────────────────────────────────────────

def _customer_photos(ro, job_names=()):
    """Only files the office marked for the customer. A photo or video on a job shown on this page sits inside
    that job, where they approve or decline it; one tied to an item on this page shows under that item; the rest
    (whole job, or a line or job not on this page) show together in one gallery. Returns (by_line, gallery,
    by_job, job_notes): by_job and job_notes are keyed by the job's name, tidied and in lower case."""
    from sqlalchemy.orm import object_session
    from app import customer_links
    from app.routes import ro_evidence
    db = object_session(ro)
    if db is None:
        return {}, [], {}, {}
    try:
        link = customer_links.settings(db, ro.id)
    except Exception:  # before the database update the page still shows, without captions or notes
        db.rollback()
        link = {"photo_notes": {}, "job_notes": {}}
    jobs = {customer_links.job_key(n) for n in job_names}
    shown = {li.id for li in ro.line_items if li.approval in ("approved", "pending")}
    by_line, gallery, by_job = {}, [], {}
    for f in ro_evidence.attachments_for(db, ro.id, customer_only=True):
        if ro_evidence.is_document(f):  # PDFs show in their own Findings and options card
            continue
        key = customer_links.job_key(getattr(f, "estimate_job", None))
        caption = (link["photo_notes"].get(str(f.id)) or {}).get("caption") or ""
        if key and key in jobs and not f.line_item_id:
            by_job.setdefault(key, []).append({"file": f, "caption": caption})
        elif f.line_item_id in shown:
            by_line.setdefault(f.line_item_id, []).append({"file": f, "caption": caption})
        else:
            gallery.append(f)
    notes = {k: v for k, v in link["job_notes"].items() if k in jobs}
    return by_line, gallery, by_job, notes


def _job_key(name):
    from app import customer_links
    return customer_links.job_key(name)


def _customer_docs(ro):
    from sqlalchemy.orm import object_session
    from app.routes import ro_evidence
    db = object_session(ro)
    return ro_evidence.customer_documents(db, ro.id) if db is not None else []


CLOSED_NOTE = ("This estimate is closed because the job was already billed or picked up. "
               "Call or text the shop if you'd like to add work.")


def closed_for_approval(ro) -> bool:
    """True when an approval link must no longer change the job's lines."""
    if (ro.status or "") in ("delivered", "cancelled"):
        return True
    return any(inv.status not in ("void", "draft") for inv in ro.invoices)


def _display_name(line) -> str:
    from app import customer_links
    return customer_links.display_name(line)


def _shop_only(line) -> bool:
    from app import customer_links
    return customer_links.shop_only(line)


def _customer_text(description) -> str:
    from app import customer_links
    return customer_links.customer_text(description)


def _optional(line) -> bool:
    return (line.description or "").strip().upper().startswith("OPTIONAL")


def _sections(ro, pending, no_charge_ids):
    """What the approval page shows, in estimate order: a job ("[Job name] ..." lines, answered as one) or a
    single line. A job's lines the customer already approved are listed in it but need no answer."""
    from app import money_rules
    by_name = {g["name"].casefold(): g for g in approval_jobs.groups(pending, no_charge_ids)}
    sections, placed = [], {}
    for li in ro.line_items:
        # Shop discounts and credits always show, like on the bill, even one added without a yes recorded.
        if li.approval not in ("approved", "pending") and not (money_rules.is_shop_credit(li) and li.approval != "declined"):
            continue
        if _shop_only(li):  # the shop's own working notes never reach the customer
            continue
        name = approval_jobs.job_of(li.description)
        if not name:
            sections.append({"job": None, "lines": [li]})
            continue
        section = placed.get(name.casefold())
        if section is None:
            g = by_name.get(name.casefold())
            charged = [x for x in pending if g and x.id in g["charged_ids"]]
            section = {"job": name, "lines": [], "key": g["key"] if g else None,
                       "ids": g["charged_ids"] if g else [], "total": g["total"] if g else 0.0,
                       "taxable": money_rules.taxed_amount(charged) if charged else 0.0,
                       # Labor in the job's answer: the shop supplies line follows the labor approved.
                       "labor": round(sum(x.total for x in charged if x.item_type == "labor"), 2)}
            placed[name.casefold()] = section
            sections.append(section)
        section["lines"].append(li)
    return sections


def _ordered_sections(sections, conditional, no_charge_ids):
    """The approval page's order: what needs an answer first (each job with its own discounts taken off its
    heading amount, so it matches the customer link), then the discounts that depend on those answers, then
    what is already approved under its own heading (found Dec 6: approved lines sat between the jobs to answer,
    and a job's heading showed its price before its own discounts)."""
    own, held = {}, {}
    for c in conditional:
        held[c["id"]] = c
        cl = c["clauses"]
        if len(cl) == 1 and cl[0]["mode"] == "all" and len(cl[0]["jobs"]) == 1 and "field" in cl[0]["jobs"][0]:
            own.setdefault(cl[0]["jobs"][0]["field"], []).append(c["amount"])
    ask, hinge, rest = [], [], []
    for s in sections:
        if s["job"] and s.get("key"):
            s["shown_total"] = round(s["total"] + sum(own.get(f"job_{s['key']}", [])), 2)
            ask.append(s)
            continue
        li = s["lines"][0] if not s["job"] else None
        if li is not None and li.approval == "pending" and li.id not in no_charge_ids:
            ask.append(s)
        elif li is not None and li.id in held and any(
                "field" in j for c in held[li.id]["clauses"] for j in c["jobs"]):
            hinge.append(s)  # a discount that waits on the jobs above
        else:
            rest.append(s)
    if not ask:
        return sections
    out = ask + hinge
    if rest:
        out += [{"divider": True, "job": None, "lines": []}] + rest
    return out


def _already_paid(ro) -> float:
    """What the customer has already paid on this job: deposits not yet on an invoice, plus payments on its
    open invoice (a deposit moves onto the invoice as a payment, so nothing is counted twice)."""
    from app import job_deposits
    invoice = job_deposits.open_invoice(ro)
    on_invoice = sum(p.amount or 0 for p in invoice.payments) if invoice is not None else 0
    return round(on_invoice + job_deposits.unapplied_total(ro), 2)


def _sign_page(request, ro, error=None, status=200, preview=False):
    pending = [li for li in ro.line_items if li.approval == "pending"]
    from app import money_rules
    rate = money_rules.tax_rate(getattr(ro, "shop_id", None))
    no_charge_ids = {li.id for li in pending if money_rules.no_charge(li)}
    sections = _sections(ro, pending, no_charge_ids)
    # Same math as the deposit text and the invoice: tax on parts not marked no tax, one option counted.
    # Shop discounts and credits always count (money_rules), even one added without a yes recorded,
    # so the running total matches the bill (found Dec 5: a $18.80 discount was on the bill, not here).
    rows = [li for li in ro.line_items if li.approval in ("approved", "pending")
            or (money_rules.is_shop_credit(li) and li.approval != "declined")]
    shown = money_rules.one_option(rows)
    subtotal = round(sum(li.total for li in shown) + money_rules.tax_on(shown), 2)
    # A discount that depends on a job (its own, or "if you approve ...") is counted by the running total
    # only once the customer's choices meet it, not as already approved (found Dec 6 on Michaela's link).
    from app import discount_conditions
    conditional = discount_conditions.for_page(ro, pending)
    held = {c["id"] for c in conditional}
    fixed = [li for li in rows if li.approval != "pending" and li.id not in held]
    shown = _ordered_sections(sections, conditional, no_charge_ids)
    terms = [p.strip() for p in _terms_text(ro).split("\n\n") if p.strip()] or None
    line_photos, job_photos, job_media, job_notes = _customer_photos(
        ro, [x["job"] for x in sections if x["job"] and x["job"] != "Other work"])
    from app import shop_supplies
    # The automatic shop supplies line is 8% of the labor done: when the customer turns labor down, the
    # running total takes its supplies off too, the same way the job's line is lowered once they submit.
    supplies = next((li for li in pending if shop_supplies.is_auto(li)), None)
    asked = [li for li in ro.line_items if li.approval in ("approved", "pending") and li.item_type == "labor"]
    supplies_info = None
    if supplies is not None and sum(li.total for li in asked) > 0:
        supplies_info = {"id": supplies.id, "full": round(supplies.total, 2),
                         "labor_all": round(sum(li.total for li in asked), 2),
                         "labor_fixed": round(sum(li.total for li in fixed if li.item_type == "labor"), 2)}
    return templates.TemplateResponse("sign_ro.html", {
        "request": request, "ro": ro, "rows": rows, "business": _shop_details(ro), "subtotal": subtotal, "pending": pending, "error": error, "terms": terms,
        "line_photos": line_photos, "job_photos": job_photos, "customer_docs": _customer_docs(ro),
        "job_media": job_media, "job_notes": job_notes, "job_key": _job_key,
        "options": approval_options.groups(pending), "tax_rate": rate,
        "no_charge_ids": no_charge_ids, "sections": shown, "has_jobs": any(x["job"] for x in sections),
        # How many Approve or Decline choices the customer makes: one per job, one per loose item.
        "choice_count": sum(1 for x in sections if (x["key"] if x["job"] else
                                                     x["lines"][0].approval == "pending" and x["lines"][0].id not in no_charge_ids)),
        "show_description": _customer_text,
        "changes": line_changes.summary(ro),
        "fixed_total": round(sum(li.total for li in fixed), 2),
        "fixed_taxable": money_rules.taxed_amount(fixed), "supplies": supplies_info,
        "conditional_discounts": conditional,
        "display_name": _display_name, "is_optional": _optional,
        "already_paid": _already_paid(ro), "as_sent_preview": preview,
    }, status_code=status, headers=PRIVATE_PAGE)


@router.get("/ro/{token}", response_class=HTMLResponse)
def sign_ro_page(request: Request, token: str, db: Session = Depends(get_db)):
    ro = _link_order(db, token)
    with tenancy.use_shop(ro.shop_id):  # the job's own shop: its name, tax, photos
        if closed_for_approval(ro) and any(li.approval == "pending" for li in ro.line_items):
            return _sign_page(request, ro, CLOSED_NOTE)
        # Signed-in staff see the page as the customer will once the approval text goes out (nothing is saved).
        from app import customer_links
        from app.routes.repair_orders import require_user
        staff = require_user(request, db) is not None
        with customer_links.as_sent(db, ro, on=staff) as previewing:
            return _sign_page(request, ro, preview=previewing)


@router.post("/ro/{token}", response_class=HTMLResponse)
async def sign_ro_submit(request: Request, token: str, db: Session = Depends(get_db)):
    ro = _link_order(db, token)
    with tenancy.use_shop(ro.shop_id):  # the approval, alerts and deposit text belong to the job's own shop
        return await _sign_ro_submit(request, ro, db)


async def _sign_ro_submit(request: Request, ro, db: Session):
    form = await request.form()
    signature_data = form.get("signature_data", "").strip()
    approved_by = form.get("approved_by", "").strip()

    pending = [li for li in ro.line_items if li.approval == "pending"]
    if not pending:
        if ro.signed_at:
            return _sign_page(request, ro)  # already decided
        return _sign_page(request, ro, "No estimate is ready for approval.", 422)
    if closed_for_approval(ro):
        # An old link must not approve work after the bill went out or the car left: the customer
        # would be agreeing to lines that aren't on the invoice they were sent.
        return _sign_page(request, ro, CLOSED_NOTE, 409)
    # A $0 line (warranty swap, parts not billed) has nothing to decide: it is recorded as approved.
    # A job ("[Job name] ..." lines) takes one answer for all its lines: parts and labor are never split.
    decisions = approval_jobs.decisions(pending, form, {li.id for li in pending if money_rules.no_charge(li)})
    if any(choice not in ("approved", "declined") for choice in decisions.values()):
        return _sign_page(request, ro, "Choose Approve or Decline for each job and item.", 422)
    if len(approval_options.groups(pending)) > 1:
        mixed = approval_options.mixed_error(pending, decisions)
        if mixed:
            return _sign_page(request, ro, mixed, 422)
    if not signature_data or signature_data in ("data:,", ""):
        return _sign_page(request, ro, "Please draw your signature before submitting.", 422)
    terms_note = ""
    terms_text = _terms_text(ro)
    if terms_text:
        if form.get("terms_ok") != "on":
            return _sign_page(request, ro, "Please tick the box to agree to the shop terms.", 422)
        import hashlib
        version = hashlib.sha256(terms_text.encode()).hexdigest()[:10]
        terms_note = f"Customer agreed to the shop terms (version {version}) when signing on {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC."

    now = datetime.now(timezone.utc)
    for li in pending:
        li.approval, li.decided_at = decisions[li.id], now
        li.approval_source, li.approval_recorded_by = "link", None
    from app import discounts
    discounts.follow_decisions(ro)  # declined everything: the shop's discounts go with it
    line_changes.answered(ro)
    if ro.signature_data and ro.signed_at:
        # Keep the first signature on file; a later approval of added work is logged on the job.
        later = (f"Customer signed again on {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC as "
                 f"{(approved_by or 'Customer')[:60]}: {sum(1 for li in pending if li.approval == 'approved')} "
                 f"approved, {sum(1 for li in pending if li.approval == 'declined')} declined.")
        ro.tech_notes = ((ro.tech_notes or "").rstrip() + "\n" + later).strip()
    else:
        ro.signature_data = signature_data
        ro.approved_by = (approved_by or "Customer")[:128]
        ro.signed_at = datetime.utcnow()
    if terms_note:  # durable proof of which terms were agreed (storage, deposits, pickup)
        ro.tech_notes = ((ro.tech_notes or "").rstrip() + "\n" + terms_note).strip()
    if pending:
        if ro.status == "waiting_approval":
            ro.status = "approval_received"
        website_alerts.queue_decision(db, ro, pending)
        approval_links.close_for(db, ro)
        try:  # owner's setting: text the 50% deposit request for what they just approved
            with db.begin_nested():
                if not money_rules.has_live_invoice(ro):  # once invoiced, the invoice asks for the money
                    deposit_requests.queue(db, ro, [li for li in pending if li.approval == "approved"])
        except Exception as exc:  # a deposit text must never stop the customer's approval from saving
            print(f"deposit_text_unavailable job={ro.id} {type(exc).__name__}")
    # A signature records authorization; starting repair work is a separate staff decision.
    db.commit()

    return templates.TemplateResponse("sign_complete.html", {
        "request": request, "ro": ro, "doc_type": "estimate", "business": _shop_details(ro),
    }, headers=PRIVATE_PAGE)


# ── Invoice signing (at pickup / final bill) ────────────────────────────────

def _customer_invoice(db, invoice_id: int, token: str):
    """The invoice behind a private link, whichever shop it belongs to: the link itself is the access."""
    return _link_invoice(db, invoice_id, token)


def _invoice_page(request, db, invoice, error: str = "", status_code: int = 200):
    signoff = invoice_signoff.for_invoice(db, invoice)
    signed = bool(signoff.signed_at) if signoff else bool(invoice.customer_signed_at)
    lines = [li for li in invoice.repair_order.line_items if li.billable]
    shop = _shop_details(invoice)
    return templates.TemplateResponse("sign_invoice.html", {
        "request": request, "invoice": invoice, "ro": invoice.repair_order, "error": error, "business": shop,
        "lines": lines, "signoff": signoff, "signed": signed,
        "statements": invoice_signoff.statement_lines(signoff.signed_statements or signoff.statements) if signoff else [],
        "label": invoice_signoff.label(invoice, signoff),
        "can_sign": not signed and (invoice.status == "sent" or (signoff is not None and invoice.status == "paid")),
        "paid_in_full": invoice_signoff.paid_in_full(invoice),
        "paid_amount": invoice_signoff.amounts(invoice)[0], "balance_due": invoice_signoff.amounts(invoice)[1],
        # Imperial's next-visit discount and referral codes aren't another shop's programs.
        "next_visit": next_visit.receipt_line(invoice) if shop["imperial"] else None,
        "share": referrals.share_line(db, invoice) if shop["imperial"] else None,
    }, headers=PRIVATE_PAGE, status_code=status_code)


@router.get("/invoice/{invoice_id}", response_class=HTMLResponse)
def sign_invoice_page(request: Request, invoice_id: int, token: str = "", db: Session = Depends(get_db)):
    invoice = _customer_invoice(db, invoice_id, token)
    with tenancy.use_shop(invoice.shop_id):  # the invoice's own shop: its name, phone and tax
        return _invoice_page(request, db, invoice)


@router.post("/invoice/{invoice_id}", response_class=HTMLResponse)
async def sign_invoice_submit(request: Request, invoice_id: int, token: str = "", db: Session = Depends(get_db)):
    invoice = _customer_invoice(db, invoice_id, token)
    with tenancy.use_shop(invoice.shop_id):
        return await _sign_invoice_submit(request, invoice, token, db)


async def _sign_invoice_submit(request: Request, invoice, token: str, db: Session):
    invoice_id = invoice.id
    signoff = invoice_signoff.for_invoice(db, invoice)
    already = signoff.signed_at if signoff else invoice.customer_signed_at
    if already or (invoice.status == "paid" and signoff is None):
        return RedirectResponse(f"/sign/invoice/{invoice_id}?token={token}", status_code=303)

    form = await request.form()
    signature_data = (form.get("signature_data") or "").strip()
    approved_by = (form.get("approved_by") or "").strip()

    if not signature_data.startswith("data:image/png;base64,") or len(signature_data) < 40:
        return _invoice_page(request, db, invoice, "Please draw your signature before submitting.", 400)
    if signoff is not None and form.get("agree") != "yes":
        return _invoice_page(request, db, invoice, "Please read the statements and tick the box to agree.", 400)
    if signoff is not None and not approved_by:
        return _invoice_page(request, db, invoice, "Please type your full name.", 400)

    invoice.customer_signature = signature_data
    invoice.customer_approved_by = approved_by or "Customer"
    invoice.customer_signed_at = datetime.utcnow()
    if signoff is not None:
        invoice_signoff.record(signoff, invoice, request, invoice.customer_approved_by, signature_data)
        ro = invoice.repair_order
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        note = (f"{invoice.customer_approved_by} signed the {invoice_signoff.label(invoice, signoff)} sign-off on the website "
                f"{stamp} (${signoff.signed_total:,.2f}, IP {signoff.signed_ip}).")
        ro.tech_notes = f"{ro.tech_notes.rstrip()}\n{note}" if ro.tech_notes else note
    # Signing acknowledges the document; only actual payment records can settle it.
    db.commit()
    return RedirectResponse(f"/sign/invoice/{invoice_id}?token={token}&signed=1", status_code=303)


def _pdf(content: bytes, filename: str):
    from fastapi.responses import Response
    return Response(content, media_type="application/pdf", headers={
        **PRIVATE_PAGE, "Content-Disposition": f'inline; filename="{filename}"'})


@router.get("/invoice/{invoice_id}/receipt.pdf")
def invoice_receipt_pdf(invoice_id: int, token: str = "", db: Session = Depends(get_db)):
    """The paid receipt to keep. Only once the invoice is paid in full."""
    invoice = _customer_invoice(db, invoice_id, token)
    with tenancy.use_shop(invoice.shop_id):
        return _receipt_pdf(db, invoice)


def _receipt_pdf(db, invoice):
    from app import invoice_documents
    if not invoice_signoff.paid_in_full(invoice):
        raise HTTPException(status_code=404, detail="Not found")
    signoff = invoice_signoff.for_invoice(db, invoice)
    name = invoice_signoff.label(invoice, signoff).replace(" ", "_").replace("#", "")
    return _pdf(invoice_documents.receipt_pdf(invoice, signoff), f"{invoice_documents.letterhead(invoice.shop_id)['file']}_Receipt_{name}.pdf")


@router.get("/invoice/{invoice_id}/signed.pdf")
def invoice_signed_pdf(invoice_id: int, token: str = "", db: Session = Depends(get_db)):
    """The signed sign-off, with the signature and when and where it was signed."""
    invoice = _customer_invoice(db, invoice_id, token)
    with tenancy.use_shop(invoice.shop_id):
        return _signed_pdf(db, invoice)


def _signed_pdf(db, invoice):
    from app import invoice_documents
    signoff = invoice_signoff.for_invoice(db, invoice)
    if signoff is None or not signoff.signed_at:
        raise HTTPException(status_code=404, detail="Not found")
    name = invoice_signoff.label(invoice, signoff).replace(" ", "_").replace("#", "")
    return _pdf(invoice_documents.signed_pdf(invoice, signoff), f"{invoice_documents.letterhead(invoice.shop_id)['file']}_Signed_{name}.pdf")
