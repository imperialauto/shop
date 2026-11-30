"""Port to port on mobile jobs: the job page's trip buttons, the phone-times setup page in Settings, and the
link a phone's Shortcuts automations post to. Nothing here texts, calls or emails anyone."""
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import port_times, uhaul
from app.auth import get_current_user
from app.database import get_db
from app.models import RepairOrder, User
from app.templating import Jinja2Templates

router = APIRouter()
hook_router = APIRouter()
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "..", "templates"))
STAFF = ("owner", "admin", "office", "tech")
NOTES = {
    "left": "Left shop marked.", "on_site": "On site marked.", "done": "Work done marked.",
    "back": "Back at shop marked.", "times": "Trip times saved.", "where": "Job site saved. It's on the map, so On site can mark itself when the phone gets there.",
    "where_off": "Job site saved, but it isn't on the map. Tap On site when you get there.",
}


def _user(request: Request, db: Session, roles=STAFF):
    try:
        user = get_current_user(request, db)
    except HTTPException:
        return None
    if user.role not in roles:
        raise HTTPException(403, "Your login doesn't have access to this.")
    return user


def _who(user) -> str:
    return (user.full_name or user.username or "staff")[:64]


def _job(db: Session, ro_id: int) -> RepairOrder:
    if not port_times.ready(db):
        raise HTTPException(503, "Port to port isn't switched on yet.")
    ro = db.get(RepairOrder, ro_id)
    if ro is None:
        raise HTTPException(404)
    if uhaul.for_job(db, ro.id) is not None:
        raise HTTPException(409, "U-Haul trips are marked on the U-Haul page.")
    return ro


def _back(request: Request, ro_id: int, note: str) -> RedirectResponse:
    request.session["trip_note"] = {"ro": ro_id, "note": note[:200]}
    return RedirectResponse(f"/ro/{ro_id}#trip", status_code=303)


# ---------------------------------------------------------------- the job page's trip card

@router.post("/ro/{ro_id}/trip/step")
async def step(ro_id: int, request: Request, db: Session = Depends(get_db)):
    user = _user(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    ro = _job(db, ro_id)
    to = str((await request.form()).get("to", ""))
    try:
        if to == "undo":
            cleared = port_times.undo(db, ro, _who(user))
            note = f"{port_times.LABEL[cleared]} cleared." if cleared else "Nothing to undo."
        else:
            port_times.mark(db, ro, to, _who(user))
            note = NOTES.get(to, "Saved.")
        db.commit()
    except ValueError as exc:
        db.rollback()
        note = str(exc)
    return _back(request, ro_id, note)


@router.post("/ro/{ro_id}/trip/where")
async def where(ro_id: int, request: Request, db: Session = Depends(get_db)):
    user = _user(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    ro = _job(db, ro_id)
    form = await request.form()
    try:
        found = port_times.set_where(db, ro, str(form.get("location", "")), _who(user))
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _back(request, ro_id, str(exc))
    return _back(request, ro_id, NOTES["where" if found else "where_off"])


@router.post("/ro/{ro_id}/trip/times")
async def times(ro_id: int, request: Request, db: Session = Depends(get_db)):
    user = _user(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    ro = _job(db, ro_id)
    form = await request.form()
    try:
        port_times.set_times(db, ro, {s: str(form.get(s, "")) for s in port_times.STEPS}, _who(user))
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _back(request, ro_id, str(exc))
    return _back(request, ro_id, NOTES["times"])


@router.post("/ro/{ro_id}/trip/arrived")
async def arrived(ro_id: int, request: Request, db: Session = Depends(get_db)):
    """The open job page saw the phone reach the job site. Stamps On site. Stores the time, not the position."""
    user = _user(request, db)
    if user is None:
        return JSONResponse({"ok": False, "said": "Sign in again."}, status_code=401)
    ro = _job(db, ro_id)
    try:
        data = await request.json()
        lat, lng = float(data["lat"]), float(data["lng"])
        accuracy = float(data["accuracy"]) if data.get("accuracy") is not None else None
    except (ValueError, KeyError, TypeError):
        return JSONResponse({"ok": False, "said": "That location didn't read."}, status_code=400)
    try:
        said = port_times.arrived(db, ro, lat, lng, accuracy, _who(user))
        db.commit()
    except ValueError as exc:
        db.rollback()
        return JSONResponse({"ok": False, "said": str(exc)}, status_code=409)
    return JSONResponse({"ok": True, "said": said})


# ---------------------------------------------------------------- phone links (owner, in Settings)

def _here(request: Request) -> str:
    """This dashboard's own address as the phone sees it (https behind Railway's proxy)."""
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    if os.getenv("RAILWAY_ENVIRONMENT"):
        proto = "https"
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}"


def _phone_page(request, db, user, new_url="", new_for="", error="", status=200):
    staff = db.query(User).filter(User.role.in_(STAFF)).order_by(User.full_name, User.username).all()
    return templates.TemplateResponse("phone_times.html", {
        "request": request, "user": user, "links": port_times.links(db), "staff": staff,
        "new_url": new_url, "new_for": new_for, "error": error,
        "local": lambda d: uhaul._local(d, "%a %b %d, %I:%M %p") if d else "",
    }, status_code=status)


def _owner_ready(request: Request, db: Session):
    user = _user(request, db, ("owner",))
    if user is not None and not port_times.ready(db):
        raise HTTPException(503, "Port to port isn't switched on yet.")
    return user


@router.get("/settings/phone-times", response_class=HTMLResponse)
def phone_links(request: Request, db: Session = Depends(get_db)):
    user = _owner_ready(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    return _phone_page(request, db, user)


@router.post("/settings/phone-times", response_class=HTMLResponse)
async def phone_link_new(request: Request, db: Session = Depends(get_db)):
    """Makes one phone's private link and shows it once. Nothing is sent to the phone."""
    user = _owner_ready(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    form = await request.form()
    try:
        person = db.get(User, int(str(form.get("user_id", "0"))))
    except ValueError:
        person = None
    if person is None or person.role not in STAFF:
        return _phone_page(request, db, user, error="Pick who carries the phone.", status=422)
    link, token = port_times.new_link(db, person, str(form.get("label", "")).strip(), user.username)
    db.commit()
    return _phone_page(request, db, user, new_url=f"{_here(request)}/webhooks/phone/{token}", new_for=link.label)


@router.post("/settings/phone-times/{link_id}/revoke")
def phone_link_revoke(link_id: int, request: Request, db: Session = Depends(get_db)):
    user = _owner_ready(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    link = db.get(port_times.PhoneLink, link_id)
    if link is not None and link.revoked_at is None:
        link.revoked_at = datetime.now(timezone.utc)
        db.commit()
    return RedirectResponse("/settings/phone-times", status_code=303)


# ---------------------------------------------------------------- the phone's Shortcuts automations

@hook_router.post("/phone/{token}/{event}")
def phone_event(token: str, event: str, db: Session = Depends(get_db)):
    """An iPhone Shortcuts automation: leave (left the shop) or back (got back to the shop).
    The token in the address is the phone's private link. The answer is what the Shortcut shows."""
    if event not in ("leave", "back") or not port_times.ready(db):
        raise HTTPException(404)
    link = port_times.find_link(db, token)
    if link is None:
        raise HTTPException(404)
    try:
        said = (port_times.phone_leave if event == "leave" else port_times.phone_back)(db, link)
        db.commit()
    except ValueError as exc:
        db.rollback()
        said = str(exc)
    except SQLAlchemyError:
        db.rollback()
        return JSONResponse({"said": "The dashboard couldn't save that. Tap the step on the job."}, status_code=503)
    return JSONResponse({"said": said})
