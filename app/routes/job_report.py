"""The job page's Repair report card: tech notes, test results and next steps for the customer's link and invoice
(app/job_report.py). Any staff member can add one; only the office switches what the customer sees. Texts nobody."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import job_report
from app.database import get_db
from app.models import RepairOrder
from app.routes.repair_orders import require_user

router = APIRouter()
OFFICE = ("owner", "admin", "office")


def _job(request: Request, db: Session, ro_id: int):
    user = require_user(request, db)
    if user is None:
        return None, None
    ro = db.get(RepairOrder, ro_id)
    if ro is None:
        raise HTTPException(404)
    return user, ro


def _back(ro_id: int, flag: str, why: str = "") -> RedirectResponse:
    from urllib.parse import quote
    extra = f"&why={quote(why[:160])}" if why else ""
    return RedirectResponse(f"/ro/{ro_id}?report={flag}{extra}#job-report", status_code=303)


def _int(value) -> int | None:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else None


@router.post("/{ro_id}/report")
async def add_item(request: Request, ro_id: int, db: Session = Depends(get_db)):
    user, ro = _job(request, db, ro_id)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    form = await request.form()
    office = user.role in OFFICE
    # The office can save one hidden from the start; a tech's note shows unless it reads like a shop note.
    shown = form.get("shown") == "on" if (office and "shown_choice" in form) else True
    try:
        item = job_report.add(db, ro, str(form.get("kind") or ""), str(form.get("body") or ""), user.username,
                              reading=str(form.get("reading") or ""), result=str(form.get("result") or ""),
                              estimate_job=str(form.get("estimate_job") or ""),
                              attachment_id=_int(form.get("attachment_id")), shown=shown, share_photo=office)
    except ValueError as exc:
        db.rollback()
        return _back(ro_id, "failed", str(exc))
    db.commit()
    return _back(ro_id, "hidden" if item.hidden_reason else "added")


@router.post("/{ro_id}/report/from-notes")
async def copy_note(request: Request, ro_id: int, db: Session = Depends(get_db)):
    """Copies one line of the shop-only tech notes box into the report, where it gets its own switch."""
    user, ro = _job(request, db, ro_id)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    if user.role not in OFFICE:
        raise HTTPException(403, "Only the office decides what the customer sees.")
    form = await request.form()
    lines = job_report.shop_note_lines(ro)
    index = _int(form.get("line"))
    if index is None or index >= len(lines):
        return _back(ro_id, "failed", "That note isn't in the tech notes any more.")
    kind = str(form.get("kind") or "note")
    try:
        item = job_report.add(db, ro, kind, job_report.strip_stamp(lines[index]), user.username)
    except ValueError as exc:
        db.rollback()
        return _back(ro_id, "failed", str(exc))
    db.commit()
    return _back(ro_id, "hidden" if item.hidden_reason else "added")


@router.post("/{ro_id}/report/{item_id}/show")
async def switch(request: Request, ro_id: int, item_id: int, db: Session = Depends(get_db)):
    user, ro = _job(request, db, ro_id)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    if user.role not in OFFICE:
        raise HTTPException(403, "Only the office decides what the customer sees.")
    form = await request.form()
    item = job_report.set_shown(db, ro_id, item_id, form.get("shown") == "on")
    if item is None:
        raise HTTPException(404)
    db.commit()
    return _back(ro_id, "shown" if item.shown else "hidden-now")


@router.post("/{ro_id}/report/{item_id}/delete")
def delete_item(request: Request, ro_id: int, item_id: int, db: Session = Depends(get_db)):
    user, ro = _job(request, db, ro_id)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    item = job_report.get(db, ro_id, item_id)
    if item is None:
        raise HTTPException(404)
    if user.role not in OFFICE and item.created_by != user.username:
        raise HTTPException(403, "Only the office or whoever wrote it can remove it.")
    job_report.remove(db, ro_id, item_id)
    db.commit()
    return _back(ro_id, "removed")
