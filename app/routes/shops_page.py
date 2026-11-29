"""Platform page for the multi-shop version: Imperial's owner lists shops and adds a test shop
with its first owner login. Hidden unless MULTI_SHOP_ENABLED is "true". Sends nothing."""
import logging
import re

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app import tenancy
from app.auth import get_current_user, hash_password
from app.database import get_db
from app.models import Customer, RepairOrder, User
from app.routes.staff import USERNAME, password_ok
from app.shop_model import KINDS, Shop

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
log = logging.getLogger("uvicorn.error")
SLUG = re.compile(r"[^a-z0-9]+")
ERRORS = {
    "name": "Give the shop a name.",
    "kind": "Choose what kind of shop it is.",
    "username": "Use 3 or more lowercase letters or numbers for the owner's username.",
    "taken": "That username or shop is already in use.",
    "password": "The owner's temporary password needs at least 12 characters.",
}


def _platform_owner(request: Request, db: Session) -> User:
    if not tenancy.enabled():
        raise HTTPException(404)
    user = get_current_user(request, db)
    if user.role != "owner" or (user.shop_id or tenancy.DEFAULT_SHOP_ID) != tenancy.DEFAULT_SHOP_ID:
        raise HTTPException(403, "Only Imperial's owner can manage shops.")
    return user


@router.get("/settings/shops")
def shops_page(request: Request, saved: str = "", error: str = "", db: Session = Depends(get_db)):
    user = _platform_owner(request, db)
    with tenancy.all_shops():
        shops = db.query(Shop).order_by(Shop.id).all()
        counts = {s.id: {"logins": db.query(User).filter(User.shop_id == s.id).count(),
                         "customers": db.query(Customer).filter(Customer.shop_id == s.id).count(),
                         "jobs": db.query(RepairOrder).filter(RepairOrder.shop_id == s.id).count()} for s in shops}
    return templates.TemplateResponse(request, "shops.html", {"request": request, "user": user, "shops": shops, "counts": counts,
                                                     "kinds": KINDS, "saved": saved, "error": ERRORS.get(error, "")})


@router.post("/settings/shops")
def add_shop(request: Request, name: str = Form(""), kind: str = Form("shop"), phone: str = Form(""),
             track_arrivals: str = Form(""), owner_name: str = Form(""), username: str = Form(""),
             password: str = Form(""), db: Session = Depends(get_db)):
    admin = _platform_owner(request, db)
    name, username = name.strip()[:128], username.strip().lower()

    def back(key):
        return RedirectResponse(f"/settings/shops?error={key}", status_code=303)
    if not name:
        return back("name")
    if kind not in KINDS:
        return back("kind")
    if not USERNAME.fullmatch(username):
        return back("username")
    if not password_ok(password):
        return back("password")
    slug = SLUG.sub("-", name.lower()).strip("-")[:64] or "shop"
    with tenancy.all_shops():
        if db.query(User).filter(User.username == username).first() or db.query(Shop).filter(Shop.slug == slug).first():
            return back("taken")
        shop = Shop(slug=slug, name=name, kind=kind, phone=phone.strip()[:32] or None,
                    track_arrivals=track_arrivals == "on", is_test=True)
        db.add(shop)
        db.flush()
        db.add(User(username=username, full_name=owner_name.strip()[:128] or None, password_hash=hash_password(password),
                    role="owner", is_active=True, must_change_password=True, shop_id=shop.id))
        db.commit()
    log.info("shop_created by=%s shop=%s kind=%s", admin.id, shop.id, kind)
    return RedirectResponse("/settings/shops?saved=1", status_code=303)
