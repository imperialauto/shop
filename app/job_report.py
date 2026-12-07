"""The repair report on every job's customer link and invoice: technician notes, test results, before and after
photos, and what's next.

Jae, Dec 7: the customer's final invoice should show the tech notes (with a switch to hide shop-only ones), the
test results with their photos (the battery tester's reading, say), a recommended-next line ("recheck the battery
in six months") and before-and-after photos of each repair. "That should be the standard for pretty much all
jobs."

Each note, test or next step is one row of job_report_items (migrations/20261207_job_report.sql) with its own
"customer sees it" switch. New rows show by default; a row that reads like a shop note (a price or cost, a PO,
a supplier, "ask him about ...") is saved hidden, and the job page says why. The job's old free-text tech notes
box (repair_orders.tech_notes) stays shop only and never reaches the customer: the office can copy a line from it
into the report, where it gets its own switch.

Before and after is a mark on a customer photo ("stage" beside its caption in customer_links.photo_notes), so a
photo already on the job only needs the mark. A repair's pair shows once it has an after photo. Until the table exists the job page says the database update is
waiting and the customer page shows no report; nothing else changes. Nothing here texts or emails anyone.
"""
import re
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text, inspect
from sqlalchemy.orm import Session

from app.database import Base

KINDS = {"note": "Technician note", "test": "Test result", "next": "Recommended next"}
RESULTS = {"pass": "Passed", "watch": "Keep an eye on it", "fail": "Failed"}
STAGES = {"before": "Before", "after": "After"}
BODY_MAX = 600
READING_MAX = 120
TABLE = "job_report_items"


class JobReportItem(Base):
    __tablename__ = TABLE
    id = Column(Integer, primary_key=True)
    repair_order_id = Column(Integer, ForeignKey("repair_orders.id"), nullable=False, index=True)
    kind = Column(String(8), nullable=False)          # note, test, next
    body = Column(Text, nullable=False)                # the note; the test's name; the next step
    reading = Column(String(120))                      # a test's reading ("12.4 V, 380 of 650 CCA")
    result = Column(String(8))                         # a test's pass, watch or fail
    estimate_job = Column(String(80))                  # the repair it belongs to ("Front air struts"), if any
    attachment_id = Column(Integer, ForeignKey("ro_attachments.id", ondelete="SET NULL"))  # a test's photo
    shown = Column(Boolean, nullable=False, default=True, server_default="true")  # the customer sees it
    hidden_reason = Column(String(80))                 # why it was saved hidden, when the shop didn't choose
    created_by = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


_ready: dict = {}


def table_ready(db: Session) -> bool:
    """True once job_report_items exists. Checked once per process after it is found."""
    bind = db.get_bind()
    key = str(bind.url)
    if _ready.get(key):
        return True
    try:
        ok = inspect(db.connection()).has_table(TABLE)
    except Exception:
        ok = False
    if ok:
        _ready[key] = True
    return ok


# ---------------------------------------------------------------- what stays shop-side

_SHOP_WORDS = [
    (re.compile(r"\$\s?\d|\b\d+(?:\.\d{2})\s?(?:dollars|bucks)\b", re.I), "it has a price in it"),
    (re.compile(r"\b(?:our|my|shop|parts?|dealer|wholesale|list)\s+(?:cost|price)s?\b|\bcost\s+(?:us|me)\b"
                r"|\bmark[\s-]?up\b|\bmargin\b|\bprofit\b|\bwholesale\b", re.I), "it mentions cost or profit"),
    (re.compile(r"\bIAC-\d{2,}\b|\bP\.?O\.?\s*#?\s*\d|\bpurchase order\b|\binvoice\s*#\s*\d", re.I), "it has a PO or supplier invoice"),
    (re.compile(r"\b(?:autozone|auto zone|partstech|parts tech|fleetpride|fleet pride|o'?reilly|napa|rockauto|"
                r"advance auto|worldpac|carquest|detroit axle)\b", re.I), "it names a supplier"),
    (re.compile(r"\b(?:ask|tell|remind|call|text)\s+(?:him|her|them|the customer|customer)\b|\bnote to self\b"
                r"|\bshop only\b|\binternal\b|\bdon'?t tell\b|\bfollow up with\b|\bremind (?:me|jae|jay)\b"
                r"|^\s*(?:todo|to do|note)\s*[:\-]", re.I), "it reads like a reminder for the shop"),
]


def shop_side(text: str) -> str:
    """Why a note reads like it's for the shop, or "" when it reads like a repair fact the customer can see."""
    for pattern, why in _SHOP_WORDS:
        if pattern.search(text or ""):
            return why
    return ""


def _tidy(text, limit):
    lines = [" ".join(part.split()) for part in str(text or "").splitlines()]
    return "\n".join(line for line in lines if line)[:limit]


# ---------------------------------------------------------------- reading and changing a job's report

def items(db: Session, ro_id: int) -> list[JobReportItem]:
    """Every row on the job, oldest first, shown or not. [] before the table exists."""
    if not table_ready(db):
        return []
    return (db.query(JobReportItem).filter(JobReportItem.repair_order_id == ro_id)
            .order_by(JobReportItem.created_at.asc(), JobReportItem.id.asc()).all())


def add(db: Session, ro, kind: str, body: str, actor: str, reading: str = "", result: str = "",
        estimate_job: str = "", attachment_id: int | None = None, shown: bool = True,
        share_photo: bool = True) -> JobReportItem:
    """Adds a note, test result or next step. A row that reads like a shop note is saved hidden, with the reason.
    share_photo=False (a tech adding it) leaves a test's photo as it is: the office decides what the customer sees.
    Raises ValueError for anything the job page should explain. Caller commits."""
    from app import approval_jobs
    from app.models import RoAttachment

    if not table_ready(db):
        raise ValueError("The repair report needs its database update first.")
    if kind not in KINDS:
        raise ValueError("Pick a technician note, a test result or a recommended next step.")
    body = _tidy(body, BODY_MAX)
    if not body:
        raise ValueError("Type the note first." if kind == "note" else
                         "Type the test's name first." if kind == "test" else "Type the next step first.")
    reading = " ".join(str(reading or "").split())[:READING_MAX] if kind == "test" else ""
    result = result if kind == "test" and result in RESULTS else None
    job = None
    if estimate_job:
        names = {(approval_jobs.job_of(li.description) or "").casefold(): approval_jobs.job_of(li.description)
                 for li in ro.line_items if approval_jobs.job_of(li.description)}
        job = names.get(" ".join(str(estimate_job).split()).casefold())
        if job is None:
            raise ValueError("That repair isn't on this job.")
    att = None
    if attachment_id:
        att = db.query(RoAttachment).filter(RoAttachment.id == int(attachment_id),
                                            RoAttachment.repair_order_id == ro.id).first()
        if att is None or not (att.content_type or "").startswith(("image/", "video/")):
            raise ValueError("That photo isn't on this job.")
    why = ""
    if shown:
        why = shop_side(" ".join(p for p in (body, reading) if p))
    item = JobReportItem(repair_order_id=ro.id, kind=kind, body=body, reading=reading or None, result=result,
                         estimate_job=job, attachment_id=att.id if att else None, shown=bool(shown) and not why,
                         hidden_reason=why or None, created_by=(actor or "staff")[:64])
    db.add(item)
    db.flush()
    if share_photo or not item.shown:
        _sync_photo(att, item.shown)
    return item


def _sync_photo(att, shown: bool) -> None:
    """A test's photo is the customer's to see exactly when the test is."""
    if att is not None:
        att.visibility = "customer" if shown else "internal"


def get(db: Session, ro_id: int, item_id: int) -> JobReportItem | None:
    if not table_ready(db):
        return None
    return db.query(JobReportItem).filter(JobReportItem.id == item_id, JobReportItem.repair_order_id == ro_id).first()


def set_shown(db: Session, ro_id: int, item_id: int, shown: bool) -> JobReportItem | None:
    """The office's switch. Turning one on is the office's own call, so it clears the reason it was hidden."""
    from app.models import RoAttachment
    item = get(db, ro_id, item_id)
    if item is None:
        return None
    item.shown = bool(shown)
    item.hidden_reason = None
    if item.attachment_id:
        _sync_photo(db.get(RoAttachment, item.attachment_id), item.shown)
    return item


def remove(db: Session, ro_id: int, item_id: int) -> bool:
    from app.models import RoAttachment
    item = get(db, ro_id, item_id)
    if item is None:
        return False
    if item.attachment_id:
        _sync_photo(db.get(RoAttachment, item.attachment_id), False)
    db.delete(item)
    return True


def shop_note_lines(ro) -> list[str]:
    """The lines of the job's old tech-notes box, so the office can copy one into the report. Shop only otherwise."""
    return [line.strip() for line in (ro.tech_notes or "").splitlines() if line.strip()][:60]


def strip_stamp(line: str) -> str:
    """"[Dec 07 09:15 AM Gio] Battery 12.1 V" or "Dec 7 9:15 AM (Claude): ..." -> the note itself."""
    text = re.sub(r"^\s*\[[^\]]{3,60}\]\s*", "", line or "")
    text = re.sub(r"^\s*[A-Z][a-z]{2} \d{1,2} \d{1,2}:\d{2} ?[AP]M \([^)]{1,40}\):\s*", "", text)
    return text.strip() or (line or "").strip()


# ---------------------------------------------------------------- what the customer sees

def photo_stage(note: dict | None) -> str:
    stage = (note or {}).get("stage") or ""
    return stage if stage in STAGES else ""


def for_customer(db: Session, ro, photo_notes: dict, shared_files: list) -> dict:
    """The report as the customer reads it: only rows switched on, photos only if the customer may see them.
    photo_ids lists every photo the report places (test photos, before and after), so the other photo sections
    don't show them twice."""
    rows = items(db, ro.id)
    shown = [r for r in rows if r.shown]
    files = {f.id: f for f in shared_files}
    tests = []
    for r in shown:
        if r.kind == "test":
            f = files.get(r.attachment_id)
            tests.append({"item": r, "file": f, "caption": (photo_notes.get(str(f.id)) or {}).get("caption", "") if f else ""})
    pairs, order = {}, []
    for f in shared_files:
        note = photo_notes.get(str(f.id)) or {}
        stage = photo_stage(note)
        if not stage:
            continue
        name = getattr(f, "estimate_job", None) or ""
        if name not in pairs:
            pairs[name] = {"job": name or "Your repair", "before": [], "after": []}
            order.append(name)
        pairs[name][stage].append({"file": f, "caption": note.get("caption") or ""})
    # A repair's before and after shows once it has an after photo; until then its before photos stay where
    # they were (under the job on the estimate, as the reason for the work).
    before_after = [pairs[n] for n in order if pairs[n]["after"]]
    placed = {t["file"].id for t in tests if t["file"]}
    placed |= {it["file"].id for p in before_after for stage in ("before", "after") for it in p[stage]}
    report = {"notes": [r for r in shown if r.kind == "note"], "tests": tests,
              "next": [r for r in shown if r.kind == "next"], "before_after": before_after,
              "photo_ids": placed, "results": RESULTS}
    report["has_any"] = bool(report["notes"] or tests or report["next"] or before_after)
    return report


def for_pdf(db: Session, ro) -> dict:
    """The rows switched on, as text for the invoice PDF (photos stay on the link)."""
    shown = [r for r in items(db, ro.id) if r.shown]
    return {"notes": [r.body for r in shown if r.kind == "note"],
            "tests": [(r.body, r.reading or "", RESULTS.get(r.result or "", "")) for r in shown if r.kind == "test"],
            "next": [r.body for r in shown if r.kind == "next"]}


def card(db: Session, ro, role: str, attachments: list, photo_notes: dict) -> dict:
    """What the job page's Repair report card needs."""
    from app import approval_jobs
    rows = items(db, ro.id)
    jobs = []
    for li in ro.line_items:
        name = approval_jobs.job_of(li.description)
        if name and name not in jobs:
            jobs.append(name)
    photos = [a for a in attachments if (a.content_type or "").startswith("image/")]
    staged = {a.id: photo_stage(photo_notes.get(str(a.id))) for a in attachments}
    return {"ready": table_ready(db), "rows": rows, "office": role in ("owner", "admin", "office"),
            "kinds": KINDS, "results": RESULTS, "jobs": jobs, "photos": photos,
            "shop_lines": shop_note_lines(ro), "strip_stamp": strip_stamp,
            "before_count": sum(1 for s in staged.values() if s == "before"),
            "after_count": sum(1 for s in staged.values() if s == "after"),
            "shown_count": sum(1 for r in rows if r.shown), "hidden_count": sum(1 for r in rows if not r.shown)}
