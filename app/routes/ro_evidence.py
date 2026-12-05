"""Per-line completion and photo/file evidence on a repair order.

Kept separate on purpose: marking a line done never changes its price, its customer
approval, the RO status, an invoice or a payment. Files are internal unless the office
marks one for the customer, and customers only ever see those on their private status page.
"""
from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import LineItem, RepairOrder, RoAttachment, RoInspectionItem
from app.routes.repair_orders import require_user

router = APIRouter()
public_router = APIRouter()

MAX_BYTES = 10 * 1024 * 1024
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
    return None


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
                 inspection_area: str = Form(""), visibility: str = Form("internal")):
    user = _staff(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    _ro(db, ro_id)
    line_id, area = _place(db, ro_id, line_item_id, inspection_area)
    wants_json = "application/json" in (request.headers.get("accept") or "")
    if visibility not in ("internal", "customer"):
        raise HTTPException(422, "Choose internal or customer-visible.")
    if visibility == "customer" and user.role not in OFFICE:
        visibility = "internal"  # techs' uploads start internal; the office decides what the customer sees
    rows, rejected = [], []
    # The job page has two pickers (camera and library); the one left unused posts an empty, unnamed part.
    # (Starlette hands that part over as an empty string.)
    files = [f for f in files if not isinstance(f, str) and ((f.filename or "").strip() or (f.size or 0) > 0)]
    for upload_ in files[:12]:
        data = await upload_.read(MAX_BYTES + 1)
        name = (upload_.filename or "file").rsplit("/", 1)[-1][:200] or "file"
        kind = sniff(data[:16])
        if not data:
            rejected.append(f"{name} (empty)")
        elif len(data) > MAX_BYTES:
            rejected.append(f"{name} (over 10 MB)")
        elif kind is None:
            rejected.append(f"{name} (not a photo or PDF)")
        else:
            rows.append(RoAttachment(repair_order_id=ro_id, line_item_id=line_id, inspection_area=area,
                                     filename=name, content_type=kind, size=len(data), data=data,
                                     visibility=visibility, uploaded_by=user.username))
    if rows:
        db.add_all(rows)
        db.commit()
    if not rows and not rejected:
        rejected.append("no photo was picked")
    if wants_json:  # the photo button on an inspection item uploads in place, so unsaved checklist edits stay
        return JSONResponse({
            "saved": [{"id": r.id, "content_type": r.content_type, "filename": r.filename, "visibility": r.visibility,
                       "url": f"/ro/{ro_id}/attachments/{r.id}"} for r in rows],
            "rejected": rejected}, status_code=200 if rows else 422, headers=PRIVATE)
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


def _place(db: Session, ro_id: int, line_item_id: str, inspection_area: str) -> tuple[int | None, str | None]:
    """Where a photo goes: one line, one inspection area, or the whole job. The job page's picker sends
    "area:Brakes" in the line field; the photo button on an inspection item sends the area on its own."""
    line_item_id, area = (line_item_id or "").strip(), (inspection_area or "").strip()
    if line_item_id.startswith("area:"):
        line_item_id, area = "", line_item_id[5:].strip()
    line_id = None
    if line_item_id:
        try:
            line_id = _line(db, ro_id, int(line_item_id)).id
        except ValueError:
            raise HTTPException(422, "Pick a line from this job.")
    if area:
        if area not in areas_on_job(db, ro_id):
            raise HTTPException(422, "Pick an inspection item on this job.")
    return line_id, (area or None)


@router.post("/{ro_id}/attachments/{att_id}/place")
def place_attachment(request: Request, ro_id: int, att_id: int, db: Session = Depends(get_db),
                     place: str = Form("")):
    """Moves a photo under an inspection item, a line, or back to the whole job. Changes nothing else."""
    user = _staff(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    att = _attachment(db, ro_id, att_id)
    place = (place or "").strip()
    line_id, area = _place(db, ro_id, place if not place.startswith("line:") else place[5:], "")
    att.line_item_id, att.inspection_area = line_id, area
    db.commit()
    return _back(ro_id, f"file-{att_id}", moved=att_id)


def _attachment(db: Session, ro_id: int, att_id: int) -> RoAttachment:
    att = db.query(RoAttachment).filter(RoAttachment.id == att_id, RoAttachment.repair_order_id == ro_id).first()
    if att is None:
        raise HTTPException(404)
    return att


def _file_response(att: RoAttachment, download: bool = False) -> Response:
    disposition = "attachment" if download or att.content_type == "image/heic" else "inline"
    return Response(att.data, media_type=att.content_type, headers={
        **PRIVATE, "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(att.filename)}"})


@router.get("/{ro_id}/attachments/{att_id}")
def download(request: Request, ro_id: int, att_id: int, db: Session = Depends(get_db)):
    if _staff(request, db) is None:
        return RedirectResponse("/login", status_code=302)
    return _file_response(_attachment(db, ro_id, att_id))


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
def customer_file(token: str, att_id: int, download: int = 0, db: Session = Depends(get_db)):
    """A customer sees only files the office marked for them, only on their own job."""
    from app.main import _status_order
    ro = _status_order(db, token)
    att = db.query(RoAttachment).filter(RoAttachment.id == att_id, RoAttachment.repair_order_id == ro.id,
                                        RoAttachment.visibility == "customer").first()
    if att is None:
        raise HTTPException(404, "Not found")
    response = _file_response(att, download=bool(download))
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
        RoAttachment.id, RoAttachment.line_item_id, RoAttachment.inspection_area, RoAttachment.filename, RoAttachment.content_type,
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
