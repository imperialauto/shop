"""Inspection checklists by vehicle: the owner's lists (/settings/inspection-checklists) and the job page's
Checklist switch. Saves to Business settings only; texts nobody and changes no price."""
import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import business_settings as store
from app import inspection_checklists as checklists
from app.auth import get_current_user
from app.database import get_db
from app.models import RepairOrder
from app.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")


def _owner(request: Request, db: Session):
    user = get_current_user(request, db)
    if user.role != "owner":
        raise HTTPException(403, "Only the owner can change the checklists.")
    return user


def _page(request, user, status=200, **extra):
    return templates.TemplateResponse("inspection_checklists.html", {
        "request": request, "user": user, "lists": checklists.lists(), "max_items": checklists.MAX_ITEMS,
        "can_add": len(checklists.lists()) < checklists.MAX_LISTS, **extra}, status_code=status)


@router.get("/settings/inspection-checklists", response_class=HTMLResponse)
def show(request: Request, db: Session = Depends(get_db)):
    user = _owner(request, db)
    return _page(request, user, saved=request.query_params.get("saved"))


@router.post("/settings/inspection-checklists")
async def update(request: Request, db: Session = Depends(get_db)):
    user = _owner(request, db)
    form = await request.form()
    try:
        value = checklists.clean(checklists.DEFAULTS) if form.get("reset") == "1" else checklists.parse_form(form)
    except checklists.Invalid as exc:
        return _page(request, user, 422, error=str(exc))
    try:
        changed = store.save(db, checklists.SETTING, json.dumps(value, sort_keys=True), user.username)
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        return _page(request, user, 503, error="Checklists can't be saved until the settings table is set up.")
    store.clear_cache()
    return RedirectResponse(f"/settings/inspection-checklists?saved={1 if changed else 0}", status_code=303)


@router.post("/ro/{ro_id}/inspection/checklist")
def switch(request: Request, ro_id: int, checklist: str = Form(""), db: Session = Depends(get_db)):
    """Any signed-in staff can switch a job's checklist. Areas already checked stay on the job."""
    try:
        user = get_current_user(request, db)
    except HTTPException:
        user = None
    if not user:
        return RedirectResponse("/login", status_code=302)
    ro = db.get(RepairOrder, ro_id)
    if ro is None:
        raise HTTPException(404, "Job not found.")
    try:
        checklists.pick(db, ro, checklist, user.username)
        db.commit()
    except checklists.Invalid:
        raise HTTPException(422, "Pick one of the checklists.")
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "The checklist can't be switched until the settings table is set up.")
    store.clear_cache()
    return RedirectResponse(f"/ro/{ro_id}?checklist=1#inspection", status_code=303)
