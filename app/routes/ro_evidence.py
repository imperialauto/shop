"""Per-line completion and photo, video and file evidence on a repair order.

Kept separate on purpose: marking a line done never changes its price, its customer
approval, the RO status, an invoice or a payment. Files are internal unless the office
marks one for the customer, and customers only ever see those on their private status page.
"""
from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import LineItem, RepairOrder, RoAttachment, RoInspectionItem
from app.routes.repair_orders import require_user

router = APIRouter()
public_router = APIRouter()

MAX_BYTES = 10 * 1024 * 1024
# A phone video of what's wrong (a clunk, a leak, a light on the dash). About a minute at the phone's normal
# setting; the database keeps it, so it is capped.
MAX_VIDEO_BYTES = 100 * 1024 * 1024
MAX_UPLOAD_BYTES = 250 * 1024 * 1024  # one upload, all files together
RANGE_CHUNK = 2 * 1024 * 1024  # bytes per answer when a phone plays a video a piece at a time
VIDEO_TYPES = ("video/mp4", "video/quicktime", "video/webm")
OFFICE = ("owner", "admin", "office")
STAFF = OFFICE + ("tech",)
PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def sniff(head: bytes) -> str | None:
    """Content type from the file's own bytes, not its name or the browser's claim."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1", b"msf1"):
        return "image/heic"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    # Videos: iPhone .MOV ("qt  "), MP4 from Android and computers, WebM from some Android phones.
    if head[4:8] == b"ftyp":
        if head[8:12] == b"qt  ":
            return "video/quicktime"
        if head[8:12] in (b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V ", b"M4VP",
                          b"3gp4", b"3gp5", b"3gp6", b"3g2a", b"mmp4", b"MSNV", b"dash", b"XAVC"):
            return "video/mp4"
    if head[4:8] in (b"moov", b"wide", b"mdat", b"free") and len(head) >= 8:
        return "video/quicktime"  # older QuickTime files start with an atom other than ftyp
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    return None


def is_video(f) -> bool:
    return (getattr(f, "content_type", None) or "") in VIDEO_TYPES


def limit_for(kind: str | None) -> int:
    return MAX_VIDEO_BYTES if kind in VIDEO_TYPES else MAX_BYTES


def _staff(request: Request, db: Session):
    user = require_user(request, db)
    if user is None:
        return None
    if user.role not in STAFF:
        raise HTTPException(403, "Shop staff only.")
    return user


def _ro(db: Session, ro_id: int) -> RepairOrder:
    ro = db.get(RepairOrder, ro_id)
    if ro is None:
        raise HTTPException(404)
    return ro


def _line(db: Session, ro_id: int, li_id: int) -> LineItem:
    li = db.query(LineItem).filter(LineItem.id == li_id, LineItem.repair_order_id == ro_id).first()
    if li is None:
        raise HTTPException(404, "Line item not found.")
    return li


def _back(ro_id: int, anchor: str = "line-items", **flag) -> RedirectResponse:
    query = "&".join(f"{k}={quote(str(v))}" for k, v in flag.items())
    return RedirectResponse(f"/ro/{ro_id}{'?' + query if query else ''}#{anchor}", status_code=303)


def progress(ro: RepairOrder) -> dict:
    """Done vs workable lines. Declined and still-pending lines don't count either way."""
    workable = [li for li in ro.line_items if li.workable]
    done = [li for li in workable if li.completed_at]
    return {"done": len(done), "total": len(workable), "all_done": bool(workable) and len(done) == len(workable)}


@router.post("/{ro_id}/lines/{li_id}/complete")
def complete_line(request: Request, ro_id: int, li_id: int, db: Session = Depends(get_db)):
    user = _staff(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    li = _line(db, ro_id, li_id)
    if not li.workable:
        raise HTTPException(409, "This line isn't approved by the customer, so it can't be marked done.")
    if li.completed_at is None:
        li.completed_at = datetime.now(timezone.utc)
        li.completed_by = user.username
        db.commit()
    return _back(ro_id, done=li.id)


@router.post("/{ro_id}/lines/{li_id}/reopen")
def reopen_line(request: Request, ro_id: int, li_id: int, db: Session = Depends(get_db)):
    user = _staff(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    li = _line(db, ro_id, li_id)
    li.completed_at = None
    li.completed_by = None
    db.commit()
    return _back(ro_id, reopened=li.id)


@router.post("/{ro_id}/attachments")
async def upload(request: Request, ro_id: int, db: Session = Depends(get_db),
                 files: list[UploadFile | str] = File(...), line_item_id: str = Form(""),
                 inspection_area: str = Form(""), visibility: str = Form("internal"),
                 estimate_job: str = Form(""), caption: str = Form(""), stage: str = Form("")):
    user = _staff(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    _ro(db, ro_id)
    line_id, area, job = _place(db, ro_id, line_item_id, inspection_area, estimate_job)
    wants_json = "application/json" in (request.headers.get("accept") or "")
    if visibility not in ("internal", "customer"):
        raise HTTPException(422, "Choose internal or customer-visible.")
    if visibility == "customer" and user.role not in OFFICE:
        visibility = "internal"  # techs' uploads start internal; the office decides what the customer sees
    rows, rejected, total = [], [], 0
    # The job page has two pickers (camera and library); the one left unused posts an empty, unnamed part.
    # (Starlette hands that part over as an empty string.)
    files = [f for f in files if not isinstance(f, str) and ((f.filename or "").strip() or (f.size or 0) > 0)]
    for upload_ in files[:12]:
        name = (upload_.filename or "file").rsplit("/", 1)[-1][:200] or "file"
        head = await upload_.read(16)
        kind = sniff(head)
        if not head:
            rejected.append(f"{name} (empty)")
            continue
        if kind is None:
            rejected.append(f"{name} (not a photo, video or PDF)")
            continue
        limit = limit_for(kind)
        data = head + await upload_.read(limit + 1 - len(head))
        if len(data) > limit:
            rejected.append(f"{name} (over {limit // (1024 * 1024)} MB" + (": trim the video or record it shorter)" if kind in VIDEO_TYPES else ")"))
            continue
        if total + len(data) > MAX_UPLOAD_BYTES:
            rejected.append(f"{name} (too much in one upload: add it on its own)")
            continue
        total += len(data)
        row = RoAttachment(repair_order_id=ro_id, line_item_id=line_id, inspection_area=area, estimate_job=job,
                           filename=name, content_type=kind, size=len(data), data=data,
                           visibility=visibility, uploaded_by=user.username)
        db.add(row)
        db.commit()  # one at a time, so a big video isn't held in memory while the next one is read
        rows.append(row)
        db.expire(row, ["data"])
        del data
    caption = " ".join((caption or "").split())
    stage = stage if stage in ("before", "after") else ""  # before-and-after photos for the repair report
    if rows and (caption or stage):
        from app import customer_links
        from app.customer_links import CAPTION_MAX
        try:
            notes = customer_links.settings(db, ro_id)["photo_notes"]
            for r in rows:
                notes[str(r.id)] = {"caption": caption[:CAPTION_MAX], "area": area or "", "stage": stage}
            if customer_links.table_ready(db):
                customer_links.save(db, ro_id, user.username, photo_notes=notes)
                db.commit()
        except Exception:  # the photo is saved either way; a caption can be added on the job page later
            db.rollback()
    if not rows and not rejected:
        rejected.append("no photo or video was picked")
    if wants_json:  # the photo button on an inspection item uploads in place, so unsaved checklist edits stay
        return JSONResponse({
            "saved": [{"id": r.id, "content_type": r.content_type, "filename": r.filename, "visibility": r.visibility,
                       "estimate_job": r.estimate_job, "url": f"/ro/{ro_id}/attachments/{r.id}"} for r in rows],
            "rejected": rejected}, status_code=200 if rows else 422, headers=PRIVATE)
    if job and not line_id:
        anchor = f"job-{area_slug(job)}"
        if rejected and not rows:
            return _back(ro_id, anchor, upload="failed", why="; ".join(rejected)[:300])
        return _back(ro_id, anchor, upload=len(rows), **({"why": "; ".join(rejected)[:300]} if rejected else {}))
    if area and not line_id:
        anchor = f"area-{area_slug(area)}"
        if rejected and not rows:
            return _back(ro_id, anchor, upload="failed", why="; ".join(rejected)[:300])
        return _back(ro_id, anchor, upload=len(rows), **({"why": "; ".join(rejected)[:300]} if rejected else {}))
    if rejected and not rows:
        return _back(ro_id, "evidence", upload="failed", why="; ".join(rejected)[:300])
    return _back(ro_id, "evidence", upload=len(rows), **({"why": "; ".join(rejected)[:300]} if rejected else {}))


def area_slug(area: str) -> str:
    """Page anchor for an inspection item: "Tires and tread" -> "tires-and-tread"."""
    return "".join(c if c.isalnum() else "-" for c in (area or "").lower()).strip("-") or "other"


def areas_on_job(db: Session, ro_id: int) -> list[str]:
    """Areas a photo can go under: the job's checklist (by vehicle), the standard list, and any other area
    saved on this job."""
    from app import inspection_checklists
    listed = list(inspection_checklists.for_job(_ro(db, ro_id))["items"])
    saved = [a for (a,) in db.query(RoInspectionItem.area).filter(RoInspectionItem.repair_order_id == ro_id)]
    return list(dict.fromkeys(listed + list(INSPECTION_AREAS) + saved))


def jobs_on_estimate(ro: RepairOrder) -> list[str]:
    """The estimate's jobs (the "[Job name]" at the start of its lines), in estimate order, each once."""
    from app import approval_jobs
    found = {}
    for li in ro.line_items:
        name = approval_jobs.job_of(li.description)
        if name and name.casefold() not in found:
            found[name.casefold()] = name
    return list(found.values())


def job_media(db: Session, ro: RepairOrder, files=None) -> list[dict]:
    """For the job page: each estimate job with its photos and videos and its why note, in estimate order."""
    from app import customer_links
    files = attachments_for(db, ro.id) if files is None else files
    try:
        notes = customer_links.settings(db, ro.id)["job_notes"]
    except Exception:  # before the database update the note box still shows, empty
        db.rollback()
        notes = {}
    out = []
    for name in jobs_on_estimate(ro):
        key = customer_links.job_key(name)
        mine = [f for f in files if customer_links.job_key(getattr(f, "estimate_job", None)) == key
                and not f.line_item_id and not f.inspection_area]
        out.append({"name": name, "slug": area_slug(name), "files": mine, "why": notes.get(key, ""),
                    "shared": sum(1 for f in mine if f.visibility == "customer")})
    return out


def _place(db: Session, ro_id: int, line_item_id: str, inspection_area: str,
           estimate_job: str = "") -> tuple[int | None, str | None, str | None]:
    """Where a photo goes: one line, one inspection area, one estimate job, or the whole job. The job page's picker
    sends "area:Brakes" or "job:Front air struts" in the line field; the buttons on an inspection item or an
    estimate job send the area or job on its own."""
    line_item_id, area = (line_item_id or "").strip(), (inspection_area or "").strip()
    job = " ".join((estimate_job or "").split())
    if line_item_id.startswith("area:"):
        line_item_id, area = "", line_item_id[5:].strip()
    elif line_item_id.startswith("job:"):
        line_item_id, job = "", " ".join(line_item_id[4:].split())
    line_id = None
    if line_item_id:
        try:
            line_id = _line(db, ro_id, int(line_item_id)).id
        except ValueError:
            raise HTTPException(422, "Pick a line from this job.")
    if area:
        if area not in areas_on_job(db, ro_id):
            raise HTTPException(422, "Pick an inspection item on this job.")
    if job:
        names = {n.casefold(): n for n in jobs_on_estimate(_ro(db, ro_id))}
        if job.casefold() not in names:
            raise HTTPException(422, "Pick a job on this estimate.")
        job = names[job.casefold()]
    if line_id or area:
        job = ""  # one place at a time: a line or an item wins over a job
    return line_id, (area or None), (job or None)


@router.post("/{ro_id}/job-notes")
def save_job_note(request: Request, ro_id: int, db: Session = Depends(get_db),
                  job: str = Form(...), why: str = Form("")):
    """Why one estimate job is needed, in the shop's words. The customer reads it under that job on their link
    and on the approval page, next to its photos and videos."""
    user = _staff(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    if user.role not in OFFICE:
        raise HTTPException(403, "Only the office writes what the customer reads.")
    from app import customer_links
    names = {n.casefold(): n for n in jobs_on_estimate(_ro(db, ro_id))}
    name = names.get(" ".join((job or "").split()).casefold())
    if not name:
        raise HTTPException(422, "Pick a job on this estimate.")
    if not customer_links.set_job_note(db, ro_id, name, why, user.username):
        raise HTTPException(503, "The customer link settings need the database update first.")
    db.commit()
    saved = customer_links.settings(db, ro_id)["job_notes"].get(customer_links.job_key(name), "")
    if "application/json" in (request.headers.get("accept") or ""):
        return JSONResponse({"job": name, "why": saved}, headers=PRIVATE)
    return _back(ro_id, f"job-{area_slug(name)}", noted=1)


@router.post("/{ro_id}/attachments/{att_id}/place")
def place_attachment(request: Request, ro_id: int, att_id: int, db: Session = Depends(get_db),
                     place: str = Form("")):
    """Moves a photo under an inspection item, a line, an estimate job, or back to the whole job. Changes nothing else."""
    user = _staff(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    att = _attachment(db, ro_id, att_id)
    place = (place or "").strip()
    line_id, area, job = _place(db, ro_id, place if not place.startswith("line:") else place[5:], "")
    att.line_item_id, att.inspection_area, att.estimate_job = line_id, area, job
    db.commit()
    return _back(ro_id, f"file-{att_id}", moved=att_id)


def _attachment(db: Session, ro_id: int, att_id: int) -> RoAttachment:
    att = db.query(RoAttachment).filter(RoAttachment.id == att_id, RoAttachment.repair_order_id == ro_id).first()
    if att is None:
        raise HTTPException(404)
    return att


def _file_response(att: RoAttachment, download: bool = False, request: Request | None = None,
                   db: Session | None = None) -> Response:
    disposition = "attachment" if download or att.content_type == "image/heic" else "inline"
    headers = {**PRIVATE, "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(att.filename)}"}
    if is_video(att) and db is not None:
        return _video_response(att, request, db, headers)
    return Response(att.data, media_type=att.content_type, headers=headers)


def _byte_range(header: str | None, size: int) -> tuple[int, int] | None | bool:
    """(start, end) inclusive from "bytes=0-1" / "bytes=100-" / "bytes=-500". None: no range asked.
    False: a range that can't be served (416)."""
    if not header:
        return None
    header = header.strip()
    if not header.startswith("bytes=") or "," in header:
        return None  # several ranges at once: send the whole file, which is allowed
    first, _, last = header[6:].strip().partition("-")
    try:
        if first == "":
            length = int(last)
            if length <= 0:
                return False
            start, end = max(size - length, 0), size - 1
        else:
            start = int(first)
            end = int(last) if last else size - 1
    except ValueError:
        return None
    if start >= size or start < 0 or end < start:
        return False
    return start, min(end, size - 1)


def _slice(db: Session, att_id: int, start: int, length: int) -> bytes:
    """Part of a stored file, read in the database, so a long video is never loaded whole to play a second of it."""
    got = db.query(func.substr(RoAttachment.data, start + 1, length)).filter(RoAttachment.id == att_id).scalar()
    return bytes(got or b"")


def _video_response(att: RoAttachment, request: Request | None, db: Session, headers: dict) -> Response:
    """Videos play on a phone a piece at a time (iPhones won't play one otherwise), so ranges are answered.
    A QuickTime .MOV from an iPhone is sent as MP4, which browsers on every phone accept for the same video."""
    size = att.size or 0
    media = "video/mp4" if att.content_type == "video/quicktime" else att.content_type
    headers = {**headers, "Accept-Ranges": "bytes"}
    wanted = _byte_range(request.headers.get("range") if request is not None else None, size)
    if wanted is False:
        return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
    if wanted is not None:
        start, end = wanted
        end = min(end, start + RANGE_CHUNK - 1)  # a shorter piece than asked is fine: the player asks for the next
        body = _slice(db, att.id, start, end - start + 1)
        return Response(body, status_code=206, media_type=media,
                        headers={**headers, "Content-Range": f"bytes {start}-{start + len(body) - 1}/{size}"})
    att_id = att.id
    bind = db.get_bind()

    def pieces():
        # Own session on the same database: the request's session may be closed while a long video is still going out.
        with Session(bind=bind) as own:
            for start in range(0, size, RANGE_CHUNK):
                yield _slice(own, att_id, start, RANGE_CHUNK)

    return StreamingResponse(pieces(), media_type=media, headers={**headers, "Content-Length": str(size)})


def _file_row(db: Session, query) -> RoAttachment | None:
    """The file's details without its bytes; images and PDFs load their bytes when sent, videos are read in pieces."""
    from sqlalchemy.orm import load_only
    return query.options(load_only(RoAttachment.id, RoAttachment.repair_order_id, RoAttachment.filename,
                                   RoAttachment.content_type, RoAttachment.size, RoAttachment.visibility)).first()


@router.get("/{ro_id}/attachments/{att_id}")
def download(request: Request, ro_id: int, att_id: int, db: Session = Depends(get_db)):
    if _staff(request, db) is None:
        return RedirectResponse("/login", status_code=302)
    att = _file_row(db, db.query(RoAttachment).filter(RoAttachment.id == att_id, RoAttachment.repair_order_id == ro_id))
    if att is None:
        raise HTTPException(404)
    return _file_response(att, request=request, db=db)


@router.post("/{ro_id}/attachments/{att_id}/visibility")
def set_visibility(request: Request, ro_id: int, att_id: int, db: Session = Depends(get_db),
                   visibility: str = Form(...)):
    user = _staff(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    if user.role not in OFFICE:
        raise HTTPException(403, "Only the office decides what the customer sees.")
    if visibility not in ("internal", "customer"):
        raise HTTPException(422, "Choose internal or customer-visible.")
    _attachment(db, ro_id, att_id).visibility = visibility
    db.commit()
    return _back(ro_id, f"file-{att_id}", shared=att_id if visibility == "customer" else "")


@public_router.get("/status/{token}/files/{att_id}")
def customer_file(request: Request, token: str, att_id: int, download: int = 0, db: Session = Depends(get_db)):
    """A customer sees only files the office marked for them, only on their own job."""
    from app.main import _status_order
    ro = _status_order(db, token)
    att = _file_row(db, db.query(RoAttachment).filter(RoAttachment.id == att_id, RoAttachment.repair_order_id == ro.id,
                                                      RoAttachment.visibility == "customer"))
    if att is None:
        raise HTTPException(404, "Not found")
    response = _file_response(att, download=bool(download), request=request, db=db)
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


def is_document(f) -> bool:
    return (f.content_type or "") == "application/pdf"


def customer_documents(db: Session, ro_id: int) -> list:
    """PDF reports the office shared with the customer (findings and options and the like), oldest first."""
    return [f for f in attachments_for(db, ro_id, customer_only=True) if is_document(f)]


def attachments_for(db: Session, ro_id: int, customer_only: bool = False):
    """Metadata only; the bytes are never loaded for a page render."""
    from sqlalchemy.orm import load_only
    query = db.query(RoAttachment).options(load_only(
        RoAttachment.id, RoAttachment.line_item_id, RoAttachment.inspection_area, RoAttachment.estimate_job,
        RoAttachment.filename, RoAttachment.content_type,
        RoAttachment.size, RoAttachment.visibility, RoAttachment.uploaded_by, RoAttachment.created_at,
    )).filter(RoAttachment.repair_order_id == ro_id)
    if customer_only:
        query = query.filter(RoAttachment.visibility == "customer")
    return query.order_by(RoAttachment.created_at.asc(), RoAttachment.id.asc()).all()


def photos_by_area(files, inspection) -> tuple[dict, list]:
    """Splits photos into the ones that sit next to an inspection item and the rest. A photo tagged with an
    area that isn't on the saved checklist (or tied to a line) stays with the rest, so nothing goes missing."""
    shown = {r.area for r in inspection}
    by_area, rest = {}, []
    for f in files:
        if f.inspection_area in shown and not f.line_item_id:
            by_area.setdefault(f.inspection_area, []).append(f)
        else:
            rest.append(f)
    return by_area, rest


# Inspection checklist. The customer sees it on their private status page, next to the photos and estimate.
INSPECTION_AREAS = ("Tires and tread", "Brakes", "Fluids and leaks", "Belts and hoses", "Battery and charging",
                    "Lights and wipers", "Steering and suspension", "Filters", "Exhaust", "Warning lights")
CONDITIONS = {"good": "Looks good", "watch": "Keep an eye on it", "now": "Needs attention"}


def _areas_posted(form, ro) -> list[str]:
    """Row i's area name comes with the form (area_i), so the rows saved are the ones staff saw even if the
    job's checklist was switched meanwhile. A form without them uses the job's checklist."""
    areas, i = [], 0
    while f"area_{i}" in form and i < 60:
        areas.append(" ".join(str(form.get(f"area_{i}")).split())[:80])
        i += 1
    if areas:
        return areas
    from app import inspection_checklists
    return list(inspection_checklists.for_job(ro)["items"])


def inspection_for(db: Session, ro_id: int) -> list[RoInspectionItem]:
    """Worst first, so the customer reads what needs attention before what is fine."""
    rank = {"now": 0, "watch": 1, "good": 2}
    rows = db.query(RoInspectionItem).filter(RoInspectionItem.repair_order_id == ro_id).order_by(RoInspectionItem.id).all()
    return sorted(rows, key=lambda r: rank.get(r.condition, 3))


@router.post("/{ro_id}/inspection")
async def save_inspection(request: Request, ro_id: int, db: Session = Depends(get_db)):
    """Saves the whole checklist at once. Areas left blank are not shown. Texts nobody."""
    user = _staff(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    ro = _ro(db, ro_id)
    form = await request.form()
    rows = []
    for i, area in enumerate(_areas_posted(form, ro)):
        rows.append((area, form.get(f"cond_{i}", ""), form.get(f"note_{i}", "")))
    rows.append(((form.get("extra_area") or "").strip()[:80], form.get("extra_cond", ""), form.get("extra_note", "")))
    from app import inspection_measurements as readings_mod
    keep, seen = [], set()
    for area, condition, note in rows:
        if area and area.casefold() in seen:
            continue
        try:
            readings = readings_mod.parse(area, form) if area else {}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if readings and not condition:  # readings alone: their suggested status stands in for a pick
            condition = readings_mod.suggest(readings) or ""
            if not condition:
                raise HTTPException(422, f"{area}: pick a status. These readings don't settle it on their own.")
        if not area or not condition:
            continue
        seen.add(area.casefold())
        if condition not in CONDITIONS:
            raise HTTPException(422, "Pick good, keep an eye on it, or needs attention.")
        keep.append(RoInspectionItem(repair_order_id=ro_id, area=area, condition=condition,
                                     note=(str(note).strip()[:500] or None), recorded_by=user.username[:64],
                                     measurements=readings_mod.dump(readings)))
    db.query(RoInspectionItem).filter(RoInspectionItem.repair_order_id == ro_id).delete()
    db.add_all(keep)
    db.commit()
    query = f"?inspection={len(keep)}"
    return RedirectResponse(f"/ro/{ro_id}{query}#inspection", status_code=303)
