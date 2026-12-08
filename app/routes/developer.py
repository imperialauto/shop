"""The Developer section's own pages: /developer (opens the tab that needs a look), Health,
Logs & access, and What's new for shops that don't have the section.

Changes, Fix list and Suggestions keep their own routes; see app/dev_section.py.
"""
from datetime import timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app import agent_keys, alert_rules, change_review, dev_section
from app.appointments import PHOENIX
from app.auth import get_current_user
from app.database import get_db
from app.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
SHOWN_SENDS = 15  # the rest of the 60 fold under "Older"
ACCESS = "/developer/access"


def _owner(request: Request, db: Session):
    user = get_current_user(request, db)
    dev_section.require(user)
    return user


def _query_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def assistant_keys(db: Session, user, request: Request | None = None) -> dict:
    """The owner's assistant keys. Hidden until the feature and its tables are turned on."""
    if getattr(user, "role", None) != "owner" or not agent_keys.enabled():
        return {}
    return {"agent_api_on": True, "agent_scopes": agent_keys.SCOPES, "agent_scopes_off": agent_keys.OFF_BY_DEFAULT,
            "agent_expiry_days": agent_keys.EXPIRY_DAYS, "agent_default_days": agent_keys.DEFAULT_EXPIRY_DAYS,
            "agent_keys": db.query(agent_keys.AgentKey).order_by(agent_keys.AgentKey.id.desc()).all(),
            "agent_actions": agent_keys.recent_actions(db),
            "agent_saved": _query_int(request.query_params.get("agent_saved")) if request else None,
            "agent_revoked": bool(request and request.query_params.get("agent_revoked"))}


def keys_page() -> str:
    """Where assistant keys live: Developer > Logs & access, or Settings where the section is off."""
    return ACCESS if dev_section.enabled() else "/settings"


def send_history(db: Session, limit: int = 60) -> list[dict]:
    """Every text this system sent or tried, newest first, labeled truthfully. Failed sends sort first."""
    from app.dispatch_model import DispatchItem, DispatchOutbound
    from app.routes.alert_center import STATUS, recipient_for
    rows = db.query(DispatchOutbound).order_by(DispatchOutbound.id.desc()).limit(limit).all()
    ids = [r.item_id for r in rows if r.item_id]
    items = {i.id: i for i in db.query(DispatchItem).filter(DispatchItem.id.in_(ids)).all()} if ids else {}
    history = [{"when": (r.created_at if r.created_at.tzinfo else r.created_at.replace(tzinfo=timezone.utc)).astimezone(PHOENIX),
                "what": alert_rules.LABELS.get(r.kind, r.kind.replace("_", " ")), "item": r.item_id,
                "about": " ".join((items[r.item_id].summary if r.item_id in items else "").split())[:70],
                "status": STATUS.get(r.status, r.status), "failed": r.status == "failed",
                "recipient": recipient_for(r.kind)} for r in rows]
    return sorted(history, key=lambda h: not h["failed"])  # stable: newest first within each group


def access_page(request: Request, db: Session, user, status: int = 200, **extra):
    history = send_history(db)
    failed = sum(h["failed"] for h in history)
    return templates.TemplateResponse("developer_access.html", {
        "request": request, "user": user, "dev_tabs": dev_section.tabs(db, "access"),
        "history": history[:max(SHOWN_SENDS, failed)], "older": history[max(SHOWN_SENDS, failed):], "failed": failed,
        **assistant_keys(db, user, request), **extra}, status_code=status)


@router.get("/developer")
def developer_home(request: Request, db: Session = Depends(get_db)):
    _owner(request, db)
    return RedirectResponse(dev_section.first_needing_look(db), status_code=303)


@router.get("/developer/health", response_class=HTMLResponse)
def health(request: Request, db: Session = Depends(get_db)):
    from app import system_health
    user = _owner(request, db)
    try:
        report = system_health.report(db)
    except Exception:
        db.rollback()
        report = None
    checks = sorted(report["checks"], key=lambda c: c.get("ok", False)) if report else []
    return templates.TemplateResponse("developer_health.html", {
        "request": request, "user": user, "dev_tabs": dev_section.tabs(db, "health"),
        "checks": checks, "problems": len(report["problems"]) if report else None,
    })


@router.get(ACCESS, response_class=HTMLResponse)
def access(request: Request, db: Session = Depends(get_db)):
    user = _owner(request, db)
    return access_page(request, db, user)


@router.get("/whats-new", response_class=HTMLResponse)
def whats_new(request: Request, db: Session = Depends(get_db)):
    """What went live lately, for a shop owner who doesn't have the Developer section."""
    user = get_current_user(request, db)
    if user.role != "owner":
        raise HTTPException(403, "What's new is for the owner.")
    data = change_review.fetch()
    return templates.TemplateResponse("whats_new.html", {"request": request, "user": user,
                                                         "merged": data.get("merged") or [],
                                                         "error": data.get("error")})
