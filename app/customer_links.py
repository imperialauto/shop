"""A job's customer link: one private page per job with the bill, how to pay, what we found, photos and next work.

The page is the customer's existing status page (/status/<token>, always on imperialautophx.com), so the link the
approval text already uses gets the new sections. Nothing here texts or emails anyone: staff copy the link, or the
assistant's get_customer_link tool hands it back, and a person decides whether to send it.

Per-job choices (which sections show, a note at the top, a card-payment link, photo captions and which finding a
photo belongs under) and when the customer opened the page live in one small table, customer_links
(migrations/20261205_customer_links.sql). Until that table exists the page shows every default section and the job
page says the database update is still waiting, so deploying the code alone breaks nothing.
"""
import json
import re
import secrets
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import urlsplit

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, inspect
from sqlalchemy.orm import Session

from app.database import Base

# What the customer sees. Snap Finance is off unless the office turns it on. The repair report (app/job_report.py)
# shows only the notes and tests the shop switched on; the job's old free-text tech notes never show.
SHOWS = {
    "bill": ("Bill or estimate", True),
    "pay": ("Ways to pay", True),
    "findings": ("What we found (inspection)", True),
    "scan": ("Computer scan codes", True),
    "photos": ("Photos", True),
    "recommended": ("Recommended next work", True),
    "pdf": ("PDF download", True),
    "snap": ("Snap Finance option", False),
    "report": ("Repair report (tech notes, tests, before and after)", True),
    # Fleet customers only (app/fleet_links.py): every vehicle's past visits and booking from the link.
    "fleet": ("All their vehicles and booking (fleet customers)", True),
}
NOTE_MAX = 500
CAPTION_MAX = 140
JOB_NOTE_MAX = 600
PAY_LINK_HOSTS = ("intuit.com", "quickbooks.com")
FINISHED = ("complete", "delivered")
STATUS_WORDS = {"intake": "Request received", "diagnosing": "Checking it over", "waiting_approval": "Waiting on your okay",
                "approval_received": "Approved, getting started", "waiting_parts": "Waiting on parts",
                "in_progress": "Being worked on", "complete": "Ready for pickup", "delivered": "Picked up",
                "cancelled": "Closed"}


class CustomerLink(Base):
    __tablename__ = "customer_links"
    repair_order_id = Column(Integer, ForeignKey("repair_orders.id"), primary_key=True)
    shows = Column(Text)        # JSON {"bill": true, ...}; a missing key uses SHOWS' default
    top_note = Column(Text)     # short note at the top of the page, in the shop's words
    pay_link = Column(Text)     # QuickBooks card-payment link the owner made for this job
    # JSON {"<attachment id>": {"caption": "...", "area": "<inspection area>", "stage": "before" or "after"}}
    photo_notes = Column(Text)
    # Why each estimate job is needed, in the shop's words, shown under the job with its photos and videos
    # (migrations/20261206_job_media.sql). JSON {"<job name, lower case>": "..."}
    job_notes = Column(Text)
    first_opened_at = Column(DateTime(timezone=True))
    last_opened_at = Column(DateTime(timezone=True))
    open_count = Column(Integer, nullable=False, default=0, server_default="0")
    updated_by = Column(String(64))
    updated_at = Column(DateTime(timezone=True))


_table_ready: dict = {}


def table_ready(db: Session) -> bool:
    """True once the customer_links table exists. Checked once per process after it is found."""
    bind = db.get_bind()
    key = str(bind.url)
    if _table_ready.get(key):
        return True
    try:
        ready = inspect(db.connection()).has_table(CustomerLink.__tablename__)  # the job's own connection, so nothing unsaved is rolled back
    except Exception:
        ready = False
    if ready:
        _table_ready[key] = True
    return ready


def row(db: Session, ro_id: int, create: bool = False) -> CustomerLink | None:
    if not table_ready(db):
        return None
    found = db.get(CustomerLink, ro_id)
    if found is None and create:
        # Two saves at once (a double tap, or the customer opening the page twice) would both insert and one
        # would fail, so insert only if nobody has, then load the row either way.
        if db.get_bind().dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
            db.execute(insert(CustomerLink).values(repair_order_id=ro_id, open_count=0)
                       .on_conflict_do_nothing(index_elements=["repair_order_id"]))
            found = db.get(CustomerLink, ro_id, populate_existing=True)
        else:
            found = CustomerLink(repair_order_id=ro_id, open_count=0)
            db.add(found)
    return found


def _json(text, fallback):
    try:
        value = json.loads(text) if text else fallback
    except (TypeError, ValueError):
        return fallback
    return value if isinstance(value, type(fallback)) else fallback


def settings(db: Session, ro_id: int) -> dict:
    """The job's choices with defaults filled in. Works before the table exists."""
    link = row(db, ro_id)
    saved = _json(link.shows if link else None, {})
    shows = {key: bool(saved.get(key, default)) for key, (_label, default) in SHOWS.items()}
    return {
        "ready": table_ready(db),
        "shows": shows,
        "top_note": (link.top_note or "") if link else "",
        "pay_link": (link.pay_link or "") if link else "",
        "photo_notes": _json(link.photo_notes if link else None, {}),
        "job_notes": _json(link.job_notes if link else None, {}),
        "first_opened_at": link.first_opened_at if link else None,
        "last_opened_at": link.last_opened_at if link else None,
        "open_count": (link.open_count or 0) if link else 0,
    }


def clean_pay_link(value: str) -> str | None:
    """A QuickBooks payment link, or "" to clear it. None when it isn't one (so it is refused, not saved)."""
    value = (value or "").strip()
    if not value:
        return ""
    parts = urlsplit(value)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.username or parts.password or parts.port:
        return None
    if not any(host == h or host.endswith("." + h) for h in PAY_LINK_HOSTS):
        return None
    return value[:500]


def save(db: Session, ro_id: int, actor: str, shows: dict | None = None, top_note: str | None = None,
         pay_link: str | None = None, photo_notes: dict | None = None, job_notes: dict | None = None) -> CustomerLink:
    """Saves only what is given. Caller commits. Raises ValueError for a pay link that isn't QuickBooks."""
    link = row(db, ro_id, create=True)
    if link is None:
        raise RuntimeError("The customer link settings need the database update first.")
    if shows is not None:
        link.shows = json.dumps({k: bool(shows.get(k, d)) for k, (_l, d) in SHOWS.items()}, sort_keys=True)
    if top_note is not None:
        link.top_note = " ".join(top_note.split())[:NOTE_MAX] or None
    if pay_link is not None:
        cleaned = clean_pay_link(pay_link)
        if cleaned is None:
            raise ValueError("The card link has to be a QuickBooks payment link (https, on intuit.com).")
        link.pay_link = cleaned or None
    if photo_notes is not None:
        tidy = {}
        for att_id, note in photo_notes.items():
            caption = " ".join(str(note.get("caption") or "").split())[:CAPTION_MAX]
            area = " ".join(str(note.get("area") or "").split())[:80]
            stage = note.get("stage") if note.get("stage") in ("before", "after") else ""
            if caption or area or stage:
                tidy[str(int(att_id))] = {"caption": caption, "area": area, **({"stage": stage} if stage else {})}
        link.photo_notes = json.dumps(tidy, sort_keys=True) if tidy else None
    if job_notes is not None:
        kept = {}
        for name, why in job_notes.items():
            key = job_key(name)
            why = clean_job_note(why)
            if key and why:
                kept[key] = why
        link.job_notes = json.dumps(kept, sort_keys=True) if kept else None
    link.updated_by = actor[:64]
    link.updated_at = datetime.now(timezone.utc)
    return link


def job_key(name: str | None) -> str:
    """How a job's note is filed: its name, spaces tidied, lower case ("Front air struts" -> "front air struts")."""
    return " ".join(str(name or "").split())[:80].casefold()


def clean_job_note(why: str | None) -> str:
    """Keeps the shop's line breaks (one reason per line reads well on a phone), drops blank lines and extra spaces."""
    lines = [" ".join(part.split()) for part in str(why or "").splitlines()]
    return "\n".join(line for line in lines if line)[:JOB_NOTE_MAX]


def set_job_note(db: Session, ro_id: int, job: str, why: str, actor: str) -> bool:
    """Saves (or clears, when blank) why one estimate job is needed. False when the table isn't there yet."""
    if not table_ready(db):
        return False
    notes = settings(db, ro_id)["job_notes"]
    key = job_key(job)
    if not key:
        return False
    notes.pop(key, None)
    if clean_job_note(why):
        notes[key] = why
    save(db, ro_id, actor, job_notes=notes)
    return True


def set_photo_note(db: Session, ro_id: int, att_id: int, caption: str, area: str, actor: str,
                   stage: str | None = None) -> bool:
    """One photo's caption, finding and before/after mark (None keeps the mark it has, "" clears it).
    False when the table isn't there yet (the photo still saves)."""
    if not table_ready(db):
        return False
    notes = settings(db, ro_id)["photo_notes"]
    if stage is None:
        stage = (notes.get(str(att_id)) or {}).get("stage") or ""
    notes[str(att_id)] = {"caption": caption or "", "area": area or "", "stage": stage or ""}
    save(db, ro_id, actor, photo_notes=notes)
    return True


# Link previews and agents fetch the page without anyone reading it (found Dec 8: Google Messages' preview,
# Claude's own checks and a signed-out shop browser were counted as Dwight opening his link).
NOT_A_PERSON = ("bot", "crawler", "spider", "preview", "facebookexternalhit", "googlemessages", "whatsapp",
                "telegram", "slack", "discord", "skype", "linkedin", "embedly", "claude-user", "claude-agent",
                "headless", "curl/", "wget/", "python-", "python/", "httpx", "go-http", "okhttp", "node-fetch")


def check_code(ro_id: int) -> str:
    """The ?check= code for a job's link: staff and the assistant open it to look without counting an open."""
    import hashlib
    import hmac
    from app.config import SECRET_KEY
    return hmac.new(str(SECRET_KEY).encode(), f"link-check:{ro_id}".encode(), hashlib.sha256).hexdigest()[:20]


def counts_as_open(request, ro_id: int, staff: bool) -> bool:
    """True when this page view is the customer: not staff, not a check link, not a preview or agent."""
    import hmac
    if staff:
        return False
    given = (request.query_params.get("check") or "").strip()
    if given and hmac.compare_digest(given, check_code(ro_id)):
        return False
    agent = (request.headers.get("user-agent") or "").lower()
    return bool(agent) and not any(mark in agent for mark in NOT_A_PERSON)


def correct_opens(db: Session, ro_id: int, open_count: int, last_opened_at) -> dict:
    """Takes opens off that weren't the customer (a check, a preview), from the server's request log. Only
    lowers the count and only moves the last-opened time back. Caller commits."""
    link = row(db, ro_id, create=False)
    if link is None:
        raise ValueError("That job's link has no opens recorded.")
    have = link.open_count or 0
    if open_count < 0 or open_count > have:
        raise ValueError(f"The count can only go down (it is {have}).")
    if open_count == 0:
        link.first_opened_at = None
        link.last_opened_at = None
    elif last_opened_at is not None:
        current = link.last_opened_at
        if current is not None and current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        if last_opened_at.tzinfo is None:
            last_opened_at = last_opened_at.replace(tzinfo=timezone.utc)
        if current is not None and last_opened_at > current:
            raise ValueError("The last-opened time can only move back.")
        link.last_opened_at = last_opened_at
        first = link.first_opened_at
        if first is not None and first.tzinfo is None:
            first = first.replace(tzinfo=timezone.utc)
        if first is not None and first > last_opened_at:
            link.first_opened_at = last_opened_at
    link.open_count = open_count
    return {"open_count": link.open_count, "first_opened_at": link.first_opened_at,
            "last_opened_at": link.last_opened_at}


def record_open(db: Session, ro_id: int) -> None:
    """Counts a customer opening their page. Staff looking at it don't count."""
    try:
        link = row(db, ro_id, create=True)
    except Exception:  # never let counting a visit break the customer's page
        db.rollback()
        return
    if link is None:
        return
    now = datetime.now(timezone.utc)
    link.first_opened_at = link.first_opened_at or now
    link.last_opened_at = now
    link.open_count = (link.open_count or 0) + 1
    try:
        db.commit()
    except Exception:
        db.rollback()


# ---------------------------------------------------------------- the link itself

def ensure_token(db: Session, ro) -> str:
    """The job's private token, made if it has none. Caller commits."""
    if not ro.public_token:
        ro.public_token = secrets.token_urlsafe(32)
        db.flush()
    return ro.public_token


def url(ro) -> str:
    from app import public_links
    return public_links.public_url(f"/status/{ro.public_token}")


def new_token(db: Session, ro) -> str:
    """Replaces the token: the old link (and the approval and invoice links that used it) stop opening."""
    ro.public_token = secrets.token_urlsafe(32)
    db.flush()
    return ro.public_token


def expires_on(ro):
    """The day the link stops opening, or None while it has no end (not picked up, or the limit is 0)."""
    from datetime import timedelta

    from app.security_controls import value
    days = value("status_link_days_after_pickup")
    if not days or ro.status != "delivered" or not ro.updated_at:
        return None
    changed = ro.updated_at if ro.updated_at.tzinfo else ro.updated_at.replace(tzinfo=timezone.utc)
    return changed + timedelta(days=days)


# ---------------------------------------------------------------- what the page shows

def _open_invoice(ro):
    return next((i for i in ro.invoices if i.status != "void"), None)


def bill(ro) -> dict:
    """The money side of the page. Totals come from the same place the job page and get_job use
    (estimate_pdf.totals): lines that aren't declined and aren't optional, parts-only tax.
    Paid and balance come from the invoice when there is one, else from deposits recorded on the job."""
    from app import customer_estimate, estimate_pdf, job_deposits, money_rules
    sums = estimate_pdf.totals(ro)
    rec = sums["recommended"]
    split = estimate_pdf.lines(ro)
    main, notes, lines = split["main_all"], split["notes"], split["listed"]
    invoice = _open_invoice(ro)
    if invoice is not None:
        # What was billed, at the amounts billed, so the rows add up to the invoice total.
        lines = [li for li in ro.line_items if li.billable and li not in notes]
        rec = estimate_pdf._sums(lines)
        total = round(invoice.total or 0, 2)
        paid = round(invoice.paid_total + job_deposits.unapplied_total(ro), 2)
        waived = round(invoice.waived_amount or 0, 2)
        balance = round(max(total - paid - waived, 0), 2)
    else:
        total = rec["total"]
        paid = job_deposits.total(ro)
        waived = 0.0
        balance = round(max(total - paid, 0), 2)
    finished = ro.status in FINISHED or invoice is not None
    est = customer_estimate.summary(ro)
    notes = [n for n in notes if not shop_only(n)]
    no_charge_ids = {li.id for li in ro.line_items if li.approval != "declined" and money_rules.no_charge(li)}
    return {
        "title": "Your bill" if finished else "Your estimate",
        "finished": finished, "lines": lines, "notes": notes, "sections": sections(lines),
        **choices(ro, no_charge_ids),
        "parts": rec["parts"], "labor": rec["labor"], "other": rec["other"], "discount": rec["discount"],
        "tax": rec["tax"], "tax_rate": sums["tax_rate"], "total": total, "estimate_total": rec["total"],
        "paid": paid, "waived": waived, "balance": balance, "invoice": invoice,
        "pending": sum(1 for li in main if li.approval == "pending"),
        # Items the customer still has to answer anywhere on the job ($0 lines need no answer), and the $0 ones.
        "to_answer": customer_estimate.waiting_count(ro),
        # $0 work the shop lists (warranty swaps, free parts): reads "No charge", never "$0.00" or "waiting".
        "no_charge_ids": no_charge_ids,
        # The split the approval page works from: what's approved so far, and what the waiting items add.
        "approved_total": est["approved_total"], "to_answer_total": est["to_answer_total"],
        "has_options": bool(est["options"]),
    }


def recommended(ro) -> dict:
    """Optional work (lines starting OPTIONAL), each priced, with the add-on total including tax."""
    from app import estimate_pdf
    from app import shop_supplies
    sums = estimate_pdf.totals(ro)
    lines = [li for li in estimate_pdf.lines(ro)["optional"] if not shop_supplies.is_auto(li)]
    # A supplies line the shop typed is already a row; the sum row shows only the share not listed.
    listed_misc = sum(li.total for li in lines if li.item_type == "misc")
    return {"lines": lines, "total": sums["optional"]["total"], "tax": sums["optional"]["tax"],
            "supplies": round(max(sums["optional"]["other"] - listed_misc, 0), 2)}


def display_name(line) -> str:
    """A line as the customer reads it: without the shop's OPTIONAL prefix, and without a "[Job name] " prefix,
    which the approval page shows once as the job's heading (#324). Once the customer has picked between
    options, the shop's "OPTION 2 (Detroit Axle kit, in place of ...):" label goes too: it only meant something
    while they were choosing (found Dec 5 on Michaela's link)."""
    from app import approval_jobs
    text = approval_jobs.display(line.description).strip()
    if text.upper().startswith("OPTIONAL"):
        text = text[len("OPTIONAL"):].lstrip(" :,-\u2013\u2014").strip() or text
    if getattr(line, "approval", None) != "pending":
        text = _OPTION_LABEL.sub("", text, count=1).strip() or text
    return strip_shop_asides(text)


def strip_shop_asides(text: str) -> str:
    """Drop the shop's working notes in brackets, like "(budget; outside shop, price set when booked)"
    on a sublet line (found Dec 5 on Michaela's alignment line)."""
    return _SHOP_ASIDE.sub("", text or "").strip() or (text or "")


# "OPTION 2 (Detroit Axle kit, in place of the 6 OPTION 1 lines): " at the start of a line.
_OPTION_LABEL = re.compile(r"^\s*option\s*#?\s*\d+\b\s*(?:\([^)]*\))?\s*[:,\-\u2013\u2014]?\s*", re.I)
# Shop working notes in brackets: "(confirm truck is not Autoride electronic before ordering)".
_SHOP_ASIDE = re.compile(r"\s*\((?=[^)]*\b(?:confirm|before order|budget|our cost|cost \$|PO\b|invoice)\b)[^)]*\)", re.I)


def customer_text(description: str | None) -> str:
    """An old or removed line's description as the customer reads it ("was ..." and "Taken off ..." on the
    approval page): no job, OPTIONAL or OPTION labels, and no shop working notes in brackets."""
    from app import approval_jobs
    text = approval_jobs.display(description or "").strip()
    if text.upper().startswith("OPTIONAL"):
        text = text[len("OPTIONAL"):].lstrip(" :,-\u2013\u2014").strip() or text
    text = _OPTION_LABEL.sub("", text, count=1).strip() or text
    return strip_shop_asides(text)


SHOP_NOTE = re.compile(r"^\s*(?:shop\s+)?(?:note|internal)\s*[:\-]", re.I)


def shop_only(line) -> bool:
    """A $0 note the shop writes for itself ("Note: labor overlap deducted ..."): on the job page, never on
    anything the customer sees (status page, approval page, estimate PDF). Found Dec 5 on Michaela's link."""
    return (line.item_type or "") == "misc" and not (line.unit_price or 0) and bool(SHOP_NOTE.match(line.description or ""))


def sections(lines) -> list[dict]:
    """The bill's lines grouped the way the customer approves them: one block per job ("[Job name] ..."
    lines, with their parts, labor and supplies), then everything else. [{"job", "lines", "total"}].
    "job" is None when the estimate has no jobs, so a plain bill reads as before."""
    from app import approval_jobs
    found, order, loose = {}, [], []
    for li in lines:
        name = approval_jobs.job_of(li.description)
        if not name:
            loose.append(li)
            continue
        block = found.get(name.casefold())
        if block is None:
            block = found[name.casefold()] = {"job": name, "lines": [], "total": 0.0}
            order.append(block)
        block["lines"].append(li)
        block["total"] = round(block["total"] + (li.total or 0), 2)
    if loose:
        order.append({"job": "Other work" if order else None, "lines": loose,
                      "total": round(sum(li.total or 0 for li in loose), 2)})
    return order


def choices(ro, no_charge_ids, include_unsent: bool = False) -> dict:
    """What the customer still decides: one answer per job, one per loose item ($0 lines need none).
    include_unsent counts lines not sent yet too, as the page reads once the text marks them waiting."""
    from app import approval_jobs
    states = ("pending", None) if include_unsent else ("pending",)
    waiting = [li for li in ro.line_items if li.approval in states and li.id not in no_charge_ids]
    jobs = approval_jobs.groups(waiting, no_charge_ids)
    in_jobs = {i for g in jobs for i in g["ids"]}
    return {"jobs_to_answer": len(jobs), "items_to_answer": sum(1 for li in waiting if li.id not in in_jobs)}


def to_answer_words(ro) -> tuple[str, int]:
    """("4 jobs and 3 items", 7): the same count the customer's page shows once the text goes out."""
    from app import money_rules
    no_charge_ids = {li.id for li in ro.line_items if li.approval != "declined" and money_rules.no_charge(li)}
    c = choices(ro, no_charge_ids, include_unsent=True)
    jobs, items = c["jobs_to_answer"], c["items_to_answer"]
    parts = []
    if jobs:
        parts.append(f"{jobs} job{'s' if jobs != 1 else ''}")
    if items or not jobs:
        parts.append(f"{items} item{'s' if items != 1 else ''}")
    return " and ".join(parts), jobs + items


@contextmanager
def as_sent(db: Session, ro, on: bool = True):
    """Staff preview of the customer's pages as they read once the approval text goes out: lines not sent
    yet show as waiting on the customer (sending marks them so). Nothing is saved: the lines go back as
    they were and nothing is flushed while the page is drawn. Yields True when anything was unsent."""
    fresh = [li for li in ro.line_items if li.approval is None] if on else []
    if not fresh:
        yield False
        return
    with db.no_autoflush:
        for li in fresh:
            li.approval = "pending"
        try:
            yield True
        finally:
            for li in fresh:
                li.approval = None


def photos(db: Session, ro, notes: dict, skip: set | None = None) -> dict:
    """Customer-visible photos and videos, placed where they belong: under an estimate job, under a finding,
    under a line, or in the rest. A job photo whose job is no longer on the estimate goes with the rest.
    Photos in skip (the ones the repair report places) are left out of the sections but stay in "all"."""
    from app import approval_jobs
    from app.routes import ro_evidence
    shared = [f for f in ro_evidence.attachments_for(db, ro.id, customer_only=True) if not ro_evidence.is_document(f)]
    by_area, by_line, by_job, rest = {}, {}, {}, []
    areas = {r.area.casefold(): r.area for r in ro_evidence.inspection_for(db, ro.id)}
    jobs = {job_key(approval_jobs.job_of(li.description)) for li in ro.line_items if approval_jobs.job_of(li.description)}
    for f in shared:
        if skip and f.id in skip:
            continue
        note = notes.get(str(f.id)) or {}
        item = {"file": f, "caption": note.get("caption") or ""}
        job = job_key(getattr(f, "estimate_job", None))
        if job and job in jobs:
            by_job.setdefault(job, []).append(item)
            continue
        # The item the shop put the photo on (#295), else the item named in its caption note.
        area = areas.get((getattr(f, "inspection_area", None) or note.get("area") or "").casefold())
        if f.line_item_id and getattr(f, "inspection_area", None):
            area = None  # a photo tied to a line sits with the line
        if area:
            by_area.setdefault(area, []).append(item)
        elif f.line_item_id:
            by_line.setdefault(f.line_item_id, []).append(item)
        else:
            rest.append(item)
    return {"all": shared, "by_area": by_area, "by_line": by_line, "by_job": by_job, "rest": rest}


def pay_options(link_settings: dict) -> dict:
    from app import business_settings, payment_options
    snap = ""
    if link_settings["shows"].get("snap"):
        snap = (business_settings.raw("snap_apply_link") or "").strip()
        snap = snap if snap.startswith("https://") else ""
    return {"card_link": link_settings["pay_link"], "zelle": payment_options.zelle_to(),
            "apple_pay": payment_options.apple_pay_to(), "snap": snap}


def page(db: Session, ro) -> dict:
    """Everything the customer page needs, as one dict."""
    from app import job_report
    from app.routes import ro_evidence
    link = settings(db, ro.id)
    report = None
    if link["shows"].get("report"):
        shared = [f for f in ro_evidence.attachments_for(db, ro.id, customer_only=True) if not ro_evidence.is_document(f)]
        report = job_report.for_customer(db, ro, link["photo_notes"], shared)
    return {"link": link, "shows": link["shows"], "bill": bill(ro), "recommended": recommended(ro),
            "photos": photos(db, ro, link["photo_notes"], report["photo_ids"] if report else None),
            "report": report, "pay": pay_options(link),
            "inspection": ro_evidence.inspection_for(db, ro.id), "job_key": job_key,
            "scans": scan_view(db, ro) if link["shows"].get("scan", True) else None,
            "fleet": fleet_view(db, ro, link)}


def fleet_view(db: Session, ro, link: dict):
    """Every vehicle a fleet customer has with us, with past visits and booking (app/fleet_links.py)."""
    from app import fleet_links
    if not fleet_links.shows(db, ro, link):
        return None
    return fleet_links.view(db, ro)


def scan_view(db: Session, ro):
    """The scan tool codes in plain words, before and after (app/scan_reports.py). None when there are none."""
    from app import scan_reports
    return scan_reports.customer_view(db, ro)
