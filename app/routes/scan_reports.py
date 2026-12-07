"""Scan tool reports on jobs: upload by hand, view, hide from the customer, swap pre/post, move to another
job, file one that's waiting on a job, and bring in past scan emails. Logic lives in app.scan_reports.
Nothing here texts or emails anyone, or changes a price.
"""
import os
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app import scan_reports
from app.database import get_db
from app.models import RepairOrder
from app.routes.repair_orders import require_user
from app.scan_reports import ScanReport
from app.templating import Jinja2Templates

router = APIRouter()
pages_router = APIRouter()
public_router = APIRouter()
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "..", "templates"))
PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
NOT_ON = "Scan reports aren't switched on yet."


def _staff(request: Request, db: Session, office: bool = False):
    user = require_user(request, db)
    if user is None:
        raise HTTPException(401, "Sign in first.")
    allowed = scan_reports.OFFICE if office else scan_reports.STAFF
    if user.role not in allowed:
        raise HTTPException(403, "That's for the shop staff.")
    if not scan_reports.ready(db):
        raise HTTPException(503, NOT_ON)
    return user


def _back(ro_id: int, **flag) -> RedirectResponse:
    query = "&".join(f"{k}={quote(str(v))}" for k, v in flag.items() if v not in (None, ""))
    return RedirectResponse(f"/ro/{ro_id}{'?' + query if query else ''}#scans", status_code=303)


def _scan(db: Session, ro_id: int, scan_id: int) -> ScanReport:
    scan = db.query(ScanReport).filter(ScanReport.id == scan_id, ScanReport.repair_order_id == ro_id).first()
    if scan is None:
        raise HTTPException(404, "That scan isn't on this job.")
    return scan


def _file(scan: ScanReport, download: bool = False) -> Response:
    if scan.data is None:
        raise HTTPException(404, "The report file isn't here yet.")
    name = scan.filename or "scan-report.pdf"
    disposition = "attachment" if download else "inline"
    headers = {**PRIVATE, "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name)}"}
    return Response(scan.data, media_type=scan.content_type or "application/pdf", headers=headers)


def _sniff(head: bytes) -> str | None:
    from app.routes.ro_evidence import sniff
    return sniff(head)


@router.post("/{ro_id}/scans")
async def upload(request: Request, ro_id: int, file: UploadFile = File(None), kind: str = Form(""),
                 db: Session = Depends(get_db)):
    """Upload scan: a report that never got emailed (PDF or photo). It goes on this job."""
    user = _staff(request, db)
    ro = db.get(RepairOrder, ro_id)
    if ro is None:
        raise HTTPException(404, "No such job.")
    if file is None or isinstance(file, str) or not (file.filename or "").strip():
        return _back(ro_id, scan_error="Pick the scan report first.")
    data = await file.read(scan_reports.MAX_BYTES + 1)
    if not data:
        return _back(ro_id, scan_error="That file is empty.")
    if len(data) > scan_reports.MAX_BYTES:
        return _back(ro_id, scan_error="That file is over 15 MB.")
    content_type = _sniff(data[:16])
    if content_type not in ("application/pdf", "image/jpeg", "image/png", "image/webp", "image/heic"):
        return _back(ro_id, scan_error="A scan report has to be a PDF or a photo.")
    scan = ScanReport(status="waiting", source="upload")
    db.add(scan)
    db.flush()
    name = (file.filename or "scan-report").rsplit("/", 1)[-1][:200]
    if scan_reports.read_file(db, scan, data, name, content_type) == "duplicate":
        db.rollback()
        return _back(ro_id, scan_error="That report is already here.")
    if kind in ("pre", "post"):
        scan.kind, scan.kind_from = kind, "staff"
    scan_reports.file_to(db, scan, ro, f"user:{user.id}", save_vin=True)
    note = ""
    if scan.vin and ro.vehicle is not None and (ro.vehicle.vin or "").upper() not in ("", scan.vin.upper()):
        note = f"Heads up: the report's VIN {scan.vin} isn't this job's vehicle VIN."
    db.commit()
    return _back(ro_id, scan_saved=scan.id, scan_note=note)


@router.get("/{ro_id}/scans/{scan_id}")
def view(request: Request, ro_id: int, scan_id: int, download: int = 0, db: Session = Depends(get_db)):
    _staff(request, db)
    return _file(_scan(db, ro_id, scan_id), bool(download))


@router.post("/{ro_id}/scans/{scan_id}/hide")
def hide(request: Request, ro_id: int, scan_id: int, hidden: str = Form("1"), db: Session = Depends(get_db)):
    _staff(request, db, office=True)
    scan = _scan(db, ro_id, scan_id)
    scan.hidden = hidden == "1"
    db.commit()
    return _back(ro_id, scan_hidden=scan_id if scan.hidden else "", scan_shown=scan_id if not scan.hidden else "")


@router.post("/{ro_id}/scans/{scan_id}/kind")
def set_kind(request: Request, ro_id: int, scan_id: int, kind: str = Form(...), db: Session = Depends(get_db)):
    _staff(request, db)
    if kind not in ("pre", "post"):
        raise HTTPException(422, "Pre or post.")
    scan = _scan(db, ro_id, scan_id)
    scan.kind, scan.kind_from = kind, "staff"
    db.commit()
    return _back(ro_id, scan_kind=kind)


@router.post("/{ro_id}/scans/{scan_id}/move")
def move(request: Request, ro_id: int, scan_id: int, job: str = Form(""), db: Session = Depends(get_db)):
    user = _staff(request, db, office=True)
    scan = _scan(db, ro_id, scan_id)
    number = scan_reports._job_number(job)
    target = db.get(RepairOrder, number) if number else None
    if target is None:
        return _back(ro_id, scan_error="Type the job number to move it to, like 31.")
    if target.id == ro_id:
        return _back(ro_id)
    scan.kind_from = None if scan.kind_from == "order" else scan.kind_from
    scan_reports.file_to(db, scan, target, f"user:{user.id}")
    db.commit()
    return RedirectResponse(f"/ro/{target.id}?scan_moved={ro_id}#scans", status_code=303)


# ------------------------------------------------------------------ scans not on a job yet

@pages_router.get("/scans/{scan_id}", response_class=HTMLResponse)
def waiting_page(request: Request, scan_id: int, db: Session = Depends(get_db)):
    user = _staff(request, db)
    scan = db.get(ScanReport, scan_id)
    if scan is None:
        raise HTTPException(404, "No such scan.")
    if scan.status == "filed" and scan.repair_order_id:
        return RedirectResponse(f"/ro/{scan.repair_order_id}#scans", status_code=303)
    found = scan_reports.candidates(db, scan.vin or "")
    jobs = found["open"] or found["closed"][:1] or scan_reports._no_vin_jobs(db, scan, limit=4)
    return templates.TemplateResponse("scan_waiting.html", {
        "request": request, "user": user, "scan": scan, "jobs": jobs, "found": found,
        "rows": scan_reports.customer_rows(scan), "when": scan_reports.when, "first_name": scan_reports.first_name, "msg": request.query_params.get("msg", "")})


@pages_router.get("/scans/{scan_id}/file")
def waiting_file(request: Request, scan_id: int, db: Session = Depends(get_db)):
    _staff(request, db)
    scan = db.get(ScanReport, scan_id)
    if scan is None:
        raise HTTPException(404, "No such scan.")
    return _file(scan)


@pages_router.post("/scans/{scan_id}/file")
def file_waiting(request: Request, scan_id: int, job: str = Form(""), keep_out: str = Form(""),
                 db: Session = Depends(get_db)):
    user = _staff(request, db, office=True)
    scan = db.get(ScanReport, scan_id)
    if scan is None:
        raise HTTPException(404, "No such scan.")
    actor = f"user:{user.id}"
    if keep_out:
        scan.status, scan.filed_by, scan.filed_at = "kept_out", actor, scan_reports.utc_now()
        scan_reports._withdraw(db, scan, actor, "Kept in Email only from the scan page.")
        db.commit()
        return RedirectResponse(f"/scans/{scan_id}?msg=kept", status_code=303)
    number = scan_reports._job_number(job)
    target = db.get(RepairOrder, number) if number else None
    if target is None:
        return RedirectResponse(f"/scans/{scan_id}?msg=nojob", status_code=303)
    scan_reports.file_to(db, scan, target, actor, save_vin=True)
    scan_reports._withdraw(db, scan, actor, "Put on a job from the scan page.")
    db.commit()
    return RedirectResponse(f"/ro/{target.id}?scan_saved={scan.id}#scans", status_code=303)


@pages_router.post("/scans/import")
def import_past(request: Request, back: str = Form("/"), db: Session = Depends(get_db)):
    """History import: scan emails from the last 90 days, filed by the same rules. Texts nobody."""
    _staff(request, db, office=True)
    counts = scan_reports.import_mail(db)
    db.commit()
    back = back if back.startswith("/") and not back.startswith("//") else "/"
    sep = "&" if "?" in back else "?"
    return RedirectResponse(f"{back}{sep}scan_import={counts.get('emails', 0)}-{counts.get('filed', 0) + counts.get('synced', 0)}-{counts.get('asked', 0)}", status_code=303)


# ------------------------------------------------------------------ the customer's own link

@public_router.get("/status/{token}/scans/{scan_id}")
def customer_scan(request: Request, token: str, scan_id: int, db: Session = Depends(get_db)):
    from app import customer_links
    from app.main import _status_order
    if not scan_reports.ready(db):
        raise HTTPException(404, "Not found")
    ro = _status_order(db, token)
    if not customer_links.settings(db, ro.id)["shows"].get("scan", True):
        raise HTTPException(404, "Not found")
    scan = db.query(ScanReport).filter(ScanReport.id == scan_id, ScanReport.repair_order_id == ro.id,
                                       ScanReport.status == "filed", ScanReport.hidden.is_(False)).first()
    if scan is None:
        raise HTTPException(404, "Not found")
    response = _file(scan)
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response
