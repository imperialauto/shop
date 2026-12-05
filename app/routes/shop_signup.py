"""Sign-up for other shops and mobile mechanics, and each shop's own setup page (rates, tax, hours).

Sign-up is closed unless both MULTI_SHOP_ENABLED and SHOP_SIGNUP_ENABLED are "true". It creates the shop,
its owner login and the shop's starting settings, then signs the owner in. It charges nothing and sends
nothing. New shops are test shops until Imperial's owner says otherwise on /settings/shops.

/shop/setup is for a signed-in owner of a shop other than Imperial. Imperial keeps /settings/business.
"""
import json
import logging
import os
import re
import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from app.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app import business_settings, pricing, shop_settings, tenancy
from app.auth import get_current_user, hash_password, login_user
from app.database import get_db
from app.models import User
from app.routes.account_security import client_key
from app.routes.staff import USERNAME, password_ok
from app.shop_model import KINDS, Shop

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
log = logging.getLogger("uvicorn.error")
SLUG = re.compile(r"[^a-z0-9]+")
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
TIMEZONES = {
    "America/Phoenix": "Arizona (no daylight saving)",
    "America/Los_Angeles": "Pacific",
    "America/Denver": "Mountain",
    "America/Chicago": "Central",
    "America/New_York": "Eastern",
}
STARTING_HOURS = {str(d): ["08:00", "17:00"] for d in range(5)}  # Monday to Friday, 8 to 5
SIGNUPS_PER_HOUR = 5
_recent: dict = defaultdict(deque)
ERRORS = {
    "name": "Give your shop a name.",
    "kind": "Choose what kind of shop you run.",
    "timezone": "Choose your time zone.",
    "username": "Use 3 or more lowercase letters or numbers for your username.",
    "taken": "That username or shop name is already in use.",
    "password": "Your password needs at least 12 characters.",
    "match": "The two passwords don't match.",
    "rate": "Enter labor rates between $0 and $1,000 an hour.",
    "tax": "Enter a sales tax rate between 0% and 20%.",
    "hours": "Each open day needs an opening time before its closing time.",
    "busy": "Too many sign-ups from here. Try again in an hour.",
}


def signup_open() -> bool:
    return tenancy.enabled() and os.getenv("SHOP_SIGNUP_ENABLED", "").strip().lower() == "true"


def _money(text: str) -> float | None:
    try:
        value = float(str(text).replace("$", "").replace(",", "").strip())
    except ValueError:
        return None
    return round(value, 2) if 0 <= value <= 1000 else None


def _tax_percent(text: str) -> float | None:
    try:
        value = float(str(text).replace("%", "").strip())
    except ValueError:
        return None
    return round(value / 100, 5) if 0 <= value <= shop_settings.TAX_MAX * 100 else None


def _too_many(request: Request) -> bool:
    key, now = client_key(request), time.monotonic()
    seen = _recent[key]
    while seen and now - seen[0] > 3600:
        seen.popleft()
    if len(seen) >= SIGNUPS_PER_HOUR:
        return True
    seen.append(now)
    return False


@router.get("/start-shop")
def signup_page(request: Request, error: str = ""):
    if not signup_open():
        raise HTTPException(404)
    return templates.TemplateResponse(request, "shop_signup.html", {
        "request": request, "kinds": KINDS, "timezones": TIMEZONES, "error": ERRORS.get(error, ""),
        "defaults": pricing.DEFAULT_RATES})


@router.post("/start-shop")
def signup(request: Request, name: str = Form(""), kind: str = Form(""), phone: str = Form(""),
           timezone: str = Form("America/Phoenix"), owner_name: str = Form(""), username: str = Form(""),
           password: str = Form(""), password_again: str = Form(""), shop_rate: str = Form(""),
           mobile_rate: str = Form(""), tax_percent: str = Form(""), track_arrivals: str = Form(""),
           website: str = Form(""), db: Session = Depends(get_db)):
    if not signup_open():
        raise HTTPException(404)

    def back(key):
        return RedirectResponse(f"/start-shop?error={key}", status_code=303)
    if website:  # hidden field a person never fills
        return back("busy")
    name, username = name.strip()[:128], username.strip().lower()
    if not name:
        return back("name")
    if kind not in KINDS:
        return back("kind")
    if timezone not in TIMEZONES:
        return back("timezone")
    if not USERNAME.fullmatch(username):
        return back("username")
    if not password_ok(password):
        return back("password")
    if password != password_again:
        return back("match")
    rates = {"shop": _money(shop_rate), "mobile": _money(mobile_rate or shop_rate)}
    if None in rates.values():
        return back("rate")
    # The rates a new shop didn't type start at its own shop rate (diesel, customer's parts) and no service
    # call, never Imperial's numbers. Each one can be changed on its setup page.
    rates.update(diesel=rates["shop"], cspr=rates["shop"], service_call=0.0)
    tax = _tax_percent(tax_percent)
    if tax is None:
        return back("tax")
    if _too_many(request):
        return back("busy")
    slug = SLUG.sub("-", name.lower()).strip("-")[:64] or "shop"
    settings = {"labor_rates": json.dumps(rates, sort_keys=True), "tax_rate": str(tax),
                "shop_hours": json.dumps(STARTING_HOURS, sort_keys=True)}
    with tenancy.all_shops():
        if db.query(User).filter(User.username == username).first() or db.query(Shop).filter(Shop.slug == slug).first():
            return back("taken")
        shop = Shop(slug=slug, name=name, kind=kind, phone=phone.strip()[:32] or None, timezone=timezone,
                    track_arrivals=track_arrivals == "on" and kind != "shop", is_test=True,
                    settings_json=json.dumps(settings, sort_keys=True))
        db.add(shop)
        db.flush()
        owner = User(username=username, full_name=owner_name.strip()[:128] or None, password_hash=hash_password(password),
                     role="owner", is_active=True, must_change_password=False, shop_id=shop.id)
        db.add(owner)
        db.commit()
    log.info("shop_signup shop=%s kind=%s", shop.id, kind)
    request.session.clear()
    login_user(request, owner)
    return RedirectResponse("/shop/setup?welcome=1", status_code=303)


def _shop_owner(request: Request, db: Session) -> tuple[User, Shop]:
    if not tenancy.enabled():
        raise HTTPException(404)
    user = get_current_user(request, db)
    if user.role != "owner":
        raise HTTPException(403, "Only the shop's owner can change its setup.")
    if (user.shop_id or tenancy.DEFAULT_SHOP_ID) == tenancy.DEFAULT_SHOP_ID:
        raise HTTPException(303, headers={"Location": "/settings/business"})
    with tenancy.all_shops():
        shop = db.get(Shop, user.shop_id)
    if shop is None:
        raise HTTPException(404)
    return user, shop


def _hours_rows(hours: dict) -> list[dict]:
    return [{"index": i, "day": day, "open": str(i) in hours, "opens": (hours.get(str(i)) or ["08:00", "17:00"])[0],
             "closes": (hours.get(str(i)) or ["08:00", "17:00"])[1]} for i, day in enumerate(DAYS)]


@router.get("/shop/setup")
def setup_page(request: Request, saved: str = "", welcome: str = "", error: str = "", db: Session = Depends(get_db)):
    user, shop = _shop_owner(request, db)
    try:
        hours = json.loads(business_settings.raw("shop_hours") or "{}")
    except ValueError:
        hours = {}
    tax = shop_settings.tax_rate()
    return templates.TemplateResponse(request, "shop_setup.html", {
        "request": request, "user": user, "shop": shop, "kinds": KINDS, "timezones": TIMEZONES,
        "rates": [{"key": k, "label": label, "value": v} for k, label in pricing.RATE_LABELS.items()
                  for v in [pricing.rates()[k]]],
        "tax_percent": round(tax * 100, 3), "hours": _hours_rows(hours if isinstance(hours, dict) else {}),
        "saved": saved, "welcome": welcome, "error": ERRORS.get(error, "")})


@router.post("/shop/setup")
async def save_setup(request: Request, db: Session = Depends(get_db)):
    user, shop = _shop_owner(request, db)
    form = await request.form()

    def back(key):
        return RedirectResponse(f"/shop/setup?error={key}", status_code=303)
    name = str(form.get("name", "")).strip()[:128]
    kind, timezone = str(form.get("kind", "")), str(form.get("timezone", ""))
    if not name:
        return back("name")
    if kind not in KINDS:
        return back("kind")
    if timezone not in TIMEZONES:
        return back("timezone")
    rates = {}
    for key in pricing.RATE_LABELS:
        value = _money(str(form.get(f"rate_{key}", "")))
        if value is None:
            return back("rate")
        rates[key] = value
    tax = _tax_percent(str(form.get("tax_percent", "")))
    if tax is None:
        return back("tax")
    hours = {}
    for i in range(7):
        if form.get(f"open_{i}") != "on":
            continue
        opens, closes = str(form.get(f"opens_{i}", "")), str(form.get(f"closes_{i}", ""))
        if not re.fullmatch(r"\d\d:\d\d", opens) or not re.fullmatch(r"\d\d:\d\d", closes) or opens >= closes:
            return back("hours")
        hours[str(i)] = [opens, closes]
    shop.name, shop.kind, shop.timezone = name, kind, timezone
    shop.phone = str(form.get("phone", "")).strip()[:32] or None
    shop.track_arrivals = form.get("track_arrivals") == "on" and kind != "shop"
    db.flush()
    actor = f"user:{user.id}"
    business_settings.save(db, "labor_rates", rates, actor)
    business_settings.save(db, "tax_rate", str(tax), actor)
    business_settings.save(db, "shop_hours", hours, actor)
    db.commit()
    business_settings.clear_cache()
    log.info("shop_setup_saved shop=%s by=%s", shop.id, user.id)
    return RedirectResponse("/shop/setup?saved=1", status_code=303)
