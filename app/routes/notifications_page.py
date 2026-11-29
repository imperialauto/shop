"""Notifications (/notifications): the page behind the bell.

Every alert that used to sit in the middle of Home, in one list. Clear one, or Clear all,
and it stays hidden until it changes. Show cleared brings them all back. Nothing here
contacts anyone; it only records what was cleared.
"""
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app import notifications
from app.auth import get_current_user
from app.database import get_db
from app.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")


def _user(request: Request, db: Session):
    try:
        return get_current_user(request, db)
    except HTTPException:
        return None


@router.get("/notifications", response_class=HTMLResponse)
def page(request: Request, db: Session = Depends(get_db)):
    user = _user(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    shown, hidden = notifications.visible(db, user)
    return templates.TemplateResponse("notifications/list.html", {
        "request": request, "user": user, "items": shown, "hidden": hidden,
        "read_only": request.app.state.read_only,
    })


@router.post("/notifications/clear")
def clear_one(request: Request, key: str = Form(...), db: Session = Depends(get_db)):
    user = _user(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    current = {i["key"] for i in notifications.collect(db, user)}
    if key in current:
        notifications.clear(db, [key], f"user:{user.id}")
    return RedirectResponse("/notifications", status_code=303)


@router.post("/notifications/clear-all")
def clear_all(request: Request, db: Session = Depends(get_db)):
    user = _user(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    notifications.clear(db, [i["key"] for i in notifications.collect(db, user)], f"user:{user.id}")
    return RedirectResponse("/notifications", status_code=303)


@router.post("/notifications/restore")
def restore(request: Request, db: Session = Depends(get_db)):
    user = _user(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    notifications.restore(db, f"user:{user.id}")
    return RedirectResponse("/notifications", status_code=303)
