"""Owner page for hours, booking services, prices and mobile ZIP fees."""
import json
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from app.templating import Jinja2Templates
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import business_settings as store
from app import shop_supplies
from app.auth import get_current_user
from app.database import get_db
from app import oil_reminders, pricing, review_requests
from app.public_site import BOOKABLE_SERVICES, MOBILE_OK_SERVICES, VEHICLE_CLASSES
from app.routes.invoices import METHOD_LABELS, enabled_methods

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class Invalid(ValueError):
    pass


def _owner(request: Request, db: Session):
    user = get_current_user(request, db)
    if user.role != "owner":
        raise HTTPException(403, "Only the owner can change business settings.")
    from app import shop_settings
    if shop_settings.other_shop_id() is not None:  # Imperial's page: texts and links here use Imperial's line
        raise HTTPException(303, headers={"Location": "/shop/setup"})
    return user


def _json(key: str, default):
    try:
        value = json.loads(store.raw(key) or "null")
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


def current() -> dict:
    hours = _json("shop_hours", {})
    services = _json("booking_services", {})
    zones = _json("mobile_zones", {})
    closed = {int(d) for d in (store.raw("booking_closed_days") or "").split(",") if d.strip().isdigit()}
    return {
        "hours": [{"day": name, "open": str(i) in hours, "opens": (hours.get(str(i)) or ["", ""])[0],
                   "closes": (hours.get(str(i)) or ["", ""])[1], "online": i not in closed} for i, name in enumerate(DAYS)],
        "services": [{"slug": s.slug, "name": s.name, "per": s.per, "price": (services.get(s.slug) or {}).get("price"),
                      "tiers": (services.get(s.slug) or {}).get("tiers") or {},
                      "price_type": (services.get(s.slug) or {}).get("price_type", "exact"),
                      "minutes": (services.get(s.slug) or {}).get("minutes", s.minutes),
                      "mobile": (services.get(s.slug) or {}).get("mobile") is True} for s in BOOKABLE_SERVICES],
        "zones": "\n".join(f"{z}, {v.get('fee', '')}, {v.get('travel_minutes', '')}" for z, v in sorted(zones.items()) if isinstance(v, dict)),
        "rates": [{"key": k, "label": label, "value": pricing.rates()[k]} for k, label in pricing.RATE_LABELS.items()],
        "owner_alert_batch_limit": store.owner_alert_batch_limit(),
        "owner_alert_max": store.OWNER_ALERT_MAX,
        "task_followup_days": store.task_followup_days(),
        "task_followup_max": store.TASK_FOLLOWUP_MAX,
        "automatic_customer_followups": (store.raw("automatic_customer_followups") or "").strip().lower() == "true",
        "next_visit_offer": (store.raw("next_visit_offer") or "").strip().lower() == "true",
        "automatic_review_text": (store.raw("automatic_review_text") or "").strip().lower() == "true",
        "automatic_service_checkin": (store.raw("automatic_service_checkin") or "").strip().lower() == "true",
        "google_review_link": (store.raw("google_review_link") or "").strip() or review_requests.DEFAULT_LINK,
        "automatic_deposit_text": (store.raw("automatic_deposit_text") or "").strip().lower() == "true",
        "automatic_pickup_text": (store.raw("automatic_pickup_text") or "").strip().lower() == "true",
        "automatic_oil_reminders": (store.raw("automatic_oil_reminders") or "").strip().lower() == "true",
        "oil_reminder_months": oil_reminders.months(),
        "automatic_declined_followup": (store.raw("automatic_declined_followup") or "").strip().lower() == "true",
        "automatic_diag_credit_reminder": (store.raw("automatic_diag_credit_reminder") or "").strip().lower() == "true",
        "automatic_declined_reminder": (store.raw("automatic_declined_reminder") or "").strip().lower() == "true",
        "automatic_snap_link": (store.raw("automatic_snap_link") or "").strip().lower() == "true",
        "shop_supplies": shop_supplies.rules(),
        "buffer": store.raw("shop_buffer_minutes") or "60",
        "lead": store.raw("booking_lead_minutes") or "120",
        "payment_methods": [{"key": k, "label": label, "on": k in enabled_methods()} for k, label in METHOD_LABELS.items()],
    }


def _number(text: str, label: str, low: float, high: float, whole: bool = True):
    try:
        value = int(text) if whole else round(float(text), 2)
    except ValueError:
        raise Invalid(f"{label}: enter a number.") from None
    if not low <= value <= high:
        raise Invalid(f"{label}: must be between {low:g} and {high:g}.")
    return value


def parse(form) -> dict:
    hours, closed = {}, []
    for i, name in enumerate(DAYS):
        if form.get(f"online_{i}") != "on":
            closed.append(str(i))
        if form.get(f"open_{i}") != "on":
            continue
        opens, closes = form.get(f"opens_{i}", "").strip(), form.get(f"closes_{i}", "").strip()
        if not (TIME.match(opens) and TIME.match(closes)) or opens >= closes:
            raise Invalid(f"{name}: enter an opening time before the closing time.")
        hours[str(i)] = [opens, closes]
    services = {}
    saved = _json("booking_services", {})
    for s in BOOKABLE_SERVICES:
        if f"minutes_{s.slug}" not in form:  # not on this form: keep what is saved
            if isinstance(saved.get(s.slug), dict):
                services[s.slug] = saved[s.slug]
            continue
        if s.per:  # package: starting price per vehicle class
            tiers = {}
            for key, label in VEHICLE_CLASSES.items():
                text = form.get(f"tier_{s.slug}_{key}", "").strip().lstrip("$").replace(",", "")
                if text:
                    tiers[key] = _number(text, f"{s.name} {label} price", 0, 100000, whole=False)
            entry = {"minutes": _number(form.get(f"minutes_{s.slug}", "").strip(), f"{s.name} length", 15, 480),
                     "price_type": "starting", "mobile": form.get(f"mobile_{s.slug}") == "on"}
            if tiers:
                entry["tiers"] = tiers
            services[s.slug] = entry
            continue
        price_text = form.get(f"price_{s.slug}", "").strip().lstrip("$").replace(",", "")
        entry = {"minutes": _number(form.get(f"minutes_{s.slug}", "").strip(), f"{s.name} length", 15, 480),
                 "price_type": "starting" if form.get(f"type_{s.slug}") == "starting" else "exact",
                 "mobile": form.get(f"mobile_{s.slug}") == "on"}
        if price_text:
            entry["price"] = _number(price_text, f"{s.name} price", 0, 100000, whole=False)
        services[s.slug] = entry
    zones = {}
    for number, line in enumerate(form.get("zones", "").splitlines(), 1):
        if not line.strip():
            continue
        parts = [p.strip().lstrip("$") for p in line.split(",")]
        if len(parts) != 3 or not re.fullmatch(r"\d{5}", parts[0]):
            raise Invalid(f"Mobile ZIP line {number}: use ZIP, fee, travel minutes. Example: 85307, 25, 20")
        zones[parts[0]] = {"fee": _number(parts[1], f"ZIP {parts[0]} fee", 0, 1000, whole=False),
                           "travel_minutes": _number(parts[2], f"ZIP {parts[0]} travel", 0, 240)}
    labor = {key: _number(form.get(f"rate_{key}", "").strip().lstrip("$"), label, 0, 1000, whole=False)
             for key, label in pricing.RATE_LABELS.items()}
    alerts = {}
    if "owner_alert_batch_limit" in form:
        alerts["owner_alert_batch_limit"] = str(_number(
            form.get("owner_alert_batch_limit", ""), "Owner alert batch size", 0, store.OWNER_ALERT_MAX,
        ))
    if "task_followup_days" in form:
        alerts["task_followup_days"] = str(_number(
            form.get("task_followup_days", ""), "Customer follow-up days", 1, store.TASK_FOLLOWUP_MAX,
        ))
    if "automatic_customer_followups_shown" in form:
        alerts["automatic_customer_followups"] = str(form.get("automatic_customer_followups") == "on").lower()
    if "next_visit_offer_shown" in form:
        alerts["next_visit_offer"] = str(form.get("next_visit_offer") == "on").lower()
    if "automatic_review_text_shown" in form:
        link = form.get("google_review_link", "").strip()
        if link and not review_requests.valid_link(link):
            raise Invalid("Google review link: paste the link from Ask for reviews on your Google Business Profile. It starts with https://g.page/r/")
        alerts["automatic_review_text"] = str(form.get("automatic_review_text") == "on").lower()
        alerts["google_review_link"] = link
    if "automatic_service_checkin_shown" in form:
        alerts["automatic_service_checkin"] = str(form.get("automatic_service_checkin") == "on").lower()
    if "automatic_deposit_text_shown" in form:
        alerts["automatic_deposit_text"] = str(form.get("automatic_deposit_text") == "on").lower()
    if "automatic_pickup_text_shown" in form:
        alerts["automatic_pickup_text"] = str(form.get("automatic_pickup_text") == "on").lower()
    if "automatic_oil_reminders_shown" in form:
        alerts["automatic_oil_reminders"] = str(form.get("automatic_oil_reminders") == "on").lower()
        alerts["oil_reminder_months"] = str(_number(form.get("oil_reminder_months", "").strip(),
                                                    "Oil reminder months", 1, 24))
    if "automatic_declined_followup_shown" in form:
        alerts["automatic_declined_followup"] = str(form.get("automatic_declined_followup") == "on").lower()
    if "automatic_declined_reminder_shown" in form:
        alerts["automatic_declined_reminder"] = str(form.get("automatic_declined_reminder") == "on").lower()
    if "automatic_diag_credit_reminder_shown" in form:
        alerts["automatic_diag_credit_reminder"] = str(form.get("automatic_diag_credit_reminder") == "on").lower()
    if "automatic_snap_link_shown" in form:
        alerts["automatic_snap_link"] = str(form.get("automatic_snap_link") == "on").lower()
    if "shop_supplies_shown" in form:
        saved_rule = shop_supplies.rules()
        alerts["shop_supplies_rules"] = {
            "on": form.get("shop_supplies_on") == "on",
            "rate": _number(form.get("shop_supplies_percent", "").strip().rstrip("%"), "Shop supplies percent",
                            0.5, 50, whole=False) / 100,
            # Blank means no cap.
            "cap": (None if not form.get("shop_supplies_cap", "").strip().lstrip("$")
                    else _number(form.get("shop_supplies_cap", "").strip().lstrip("$"), "Shop supplies most per job",
                                 0, 1000, whole=False)),
            "waived": saved_rule["waived"],
        }
    if any(k.startswith("pay_") for k in form.keys()) or form.get("payment_methods_shown") == "1":
        methods = [k for k in METHOD_LABELS if form.get(f"pay_{k}") == "on"]
        if not methods:
            raise Invalid("Payment methods: keep at least one turned on.")
        alerts["payment_methods"] = ",".join(methods)
    return {**alerts, "labor_rates": labor, "shop_hours": hours, "booking_closed_days": ",".join(closed), "booking_services": services, "mobile_zones": zones,
            "shop_buffer_minutes": str(_number(form.get("buffer", "").strip(), "Buffer after shop jobs", 0, 240)),
            "booking_lead_minutes": str(_number(form.get("lead", "").strip(), "Earliest online booking", 0, 10080))}


def page(request: Request, db: Session, user, status: int = 200, **extra):
    try:
        history = db.query(store.BusinessSettingChange).order_by(store.BusinessSettingChange.id.desc()).limit(15).all()
    except SQLAlchemyError:  # the settings tables are not created yet
        db.rollback()
        history, extra = [], {"not_ready": True, **extra}
    from app import referrals
    referral_report = None
    if referrals.enabled():
        try:
            referral_report = referrals.report(db)
        except SQLAlchemyError:  # the referral tables are not created yet
            db.rollback()
    return templates.TemplateResponse("business_settings.html", {"request": request, "user": user, "settings": current(), "vehicle_classes": VEHICLE_CLASSES, "mobile_ok": MOBILE_OK_SERVICES,
                                      "history": history, "referral_report": referral_report, **extra}, status_code=status)


@router.get("/settings/business", response_class=HTMLResponse)
def show(request: Request, db: Session = Depends(get_db)):
    user = _owner(request, db)
    return page(request, db, user, saved=request.query_params.get("saved") == "1")


@router.post("/settings/business")
async def update(request: Request, db: Session = Depends(get_db)):
    user = _owner(request, db)
    try:
        values = parse(await request.form())
    except Invalid as exc:
        return page(request, db, user, 422, error=str(exc))
    try:
        changed = [key for key, value in values.items() if store.save(db, key, value, user.username)]
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        return page(request, db, user, 503, error="Settings can't be saved until the settings table is set up.")
    store.clear_cache()
    return RedirectResponse(f"/settings/business?saved={1 if changed else 0}", status_code=303)
