"""Owner Alert Center: the rules for which texts reach the owner, and quiet hours."""
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from app.templating import Jinja2Templates
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import alert_rules, business_settings
from app.auth import get_current_user
from app.database import get_db

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
# Quo API success is not a carrier or handset delivery receipt, and uncertain
# customer sends are intentionally never retried automatically.
STATUS = {"sent": "Sent via Quo (delivery unconfirmed)", "failed": "Failed — review needed",
          "reserved": "Send unconfirmed", "skipped": "Not sent", "queued": "Waiting to send"}


def recipient_for(kind: str) -> str:
    """Separate owner alerts from customer replies in the same outbound log."""
    if kind == "tech_link":
        return "Tech"
    return "Customer" if kind in ("customer", "dashboard_reply", "cust_followup", "review_request") else "Owner"


def _owner(request: Request, db: Session):
    user = get_current_user(request, db)
    if user.role != "owner":
        raise HTTPException(403, "Only the owner can change alerts.")
    return user


def page(request, db, user, status=200, **extra):
    """The rules only. The send history lives on Developer > Logs & access (app/routes/developer.py)."""
    from app import dev_section
    return templates.TemplateResponse("alert_center.html", {"request": request, "user": user, "rules": alert_rules.rules(),
                                      "optional": alert_rules.OPTIONAL, "dev_section_on": dev_section.enabled(), **extra},
                                      status_code=status)


@router.get("/alerts", response_class=HTMLResponse)
def show(request: Request, db: Session = Depends(get_db)):
    user = _owner(request, db)
    return page(request, db, user, saved=request.query_params.get("saved") == "1")


@router.post("/alerts")
async def update(request: Request, db: Session = Depends(get_db)):
    user = _owner(request, db)
    form = await request.form()
    start, end = str(form.get("quiet_start", "")).strip(), str(form.get("quiet_end", "")).strip()
    if (start or end) and not (CLOCK.match(start) and CLOCK.match(end) and start != end):
        return page(request, db, user, 422, error="Quiet hours need a start and an end time, or leave both blank.")
    off = [kind for kind in alert_rules.OPTIONAL if form.get(f"on_{kind}") != "on"]
    try:
        business_settings.save(db, "alert_rules", {"quiet_start": start, "quiet_end": end, "off": off}, user.username)
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        return page(request, db, user, 503, error="Alert rules can't be saved right now.")
    business_settings.clear_cache()
    return RedirectResponse("/alerts?saved=1", status_code=303)
