"""The page a tech opens from a texted job link (/t/<link>). No login: the private link is the key, and it works
only while the job is open and the tech is still on it. Shows no prices and no customer phone number.
Nothing here texts, calls or emails anyone."""
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import port_times, tech_links, uhaul
from app.database import get_db
from app.models import RoAttachment
from app.routes.ro_evidence import MAX_BYTES, sniff
from app.public_site import BUSINESS
from app.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "..", "templates"))
SHOP = {"shop_address": f"{BUSINESS['street']}, {BUSINESS['city']}", "shop_phone": BUSINESS["phone_display"],
        "shop_tel": BUSINESS["phone_tel"]}
PRIVATE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer"}
GONE = ("This job link doesn't work anymore. The job may be closed, or a newer link was sent. "
        "Call or text the shop if you still need it.")
STEPS = ("left", "on_site", "done")
SAID = {"left": "On the way marked.", "on_site": "On site marked.", "done": "Done marked.",
        "note": "Sent to the shop.", "photo": "Photo sent to the shop."}


def _gone(request: Request) -> HTMLResponse:
    return templates.TemplateResponse("tech_link.html", {"request": request, "gone": GONE, **SHOP}, status_code=404,
                                      headers=PRIVATE)


def _back(request: Request, token: str, said: str = "", problem: str = "") -> RedirectResponse:
    request.session["tech_page"] = {"said": SAID.get(said, ""), "problem": problem[:160]}
    return RedirectResponse(f"/t/{token}", status_code=303, headers=PRIVATE)


def _trip(db: Session, ro) -> dict | None:
    """The trip buttons for a mobile job, while Port to port is on. A shop job gets none."""
    if not port_times.ready(db) or uhaul.for_job(db, ro.id) is not None:
        return None
    if port_times.mobile_appointment(db, ro.id) is None and port_times.trip_for(db, ro) is None:
        return None
    trip = port_times.trip_for(db, ro)
    nxt = port_times.next_step(trip)
    done = {s: port_times._local(getattr(trip, port_times.FIELD[s]), "%I:%M %p") if trip and getattr(trip, port_times.FIELD[s]) else ""
            for s in STEPS}
    return {"next": nxt if nxt in STEPS else None, "done": done}


@router.get("/t/{token}", response_class=HTMLResponse)
def page(token: str, request: Request, db: Session = Depends(get_db)):
    found = tech_links.find(db, token)
    if found is None:
        return _gone(request)
    link, ro, tech = found
    try:
        link.last_opened_at = datetime.now(timezone.utc)
        db.commit()
    except SQLAlchemyError:
        db.rollback()
    customer = ro.customer
    trip = port_times.trip_for(db, ro) if port_times.ready(db) else None
    address = ((trip.site_address if trip else None)
               or " ".join(((customer.address if customer else "") or "").split()))
    photos = db.query(RoAttachment.id).filter(RoAttachment.repair_order_id == ro.id,
                                              RoAttachment.uploaded_by == tech_links.name_of(tech)[:64]).count()
    flash = request.session.pop("tech_page", None) or {}
    said, problem = str(flash.get("said") or ""), str(flash.get("problem") or "")
    v = ro.vehicle
    return templates.TemplateResponse("tech_link.html", {
        "request": request, "gone": None, "token": token, "ro": ro, "tech": tech_links.first_name(tech),
        "vehicle": tech_links._vehicle(ro), "engine": (v.engine if v else None), "color": (v.color if v else None),
        "plate": (v.license_plate if v else None), "vin": (v.vin if v else None),
        "customer": (customer.first_name.split()[0] if customer and customer.first_name else ""),
        "address": address, "mobile": tech_links.is_mobile(db, ro), "concern": tech_links.concern(ro, 600),
        "trip": _trip(db, ro), "notes": tech_links.notes_from(ro, tech), "photos": photos,
        "said": said, "problem": problem, **SHOP,
    }, headers=PRIVATE)


@router.post("/t/{token}/step")
def step(token: str, request: Request, to: str = Form(""), db: Session = Depends(get_db)):
    found = tech_links.find(db, token)
    if found is None:
        return _gone(request)
    link, ro, tech = found
    if to not in STEPS or _trip(db, ro) is None:
        return _back(request, token)
    try:
        port_times.mark(db, ro, to, tech_links.name_of(tech))
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _back(request, token, problem=str(exc))
    return _back(request, token, to)


@router.post("/t/{token}/note")
def note(token: str, request: Request, note: str = Form(""), db: Session = Depends(get_db)):
    found = tech_links.find(db, token)
    if found is None:
        return _gone(request)
    link, ro, tech = found
    try:
        tech_links.add_note(ro, tech, note)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _back(request, token, problem=str(exc))
    return _back(request, token, "note")


@router.post("/t/{token}/photo")
async def photo(token: str, request: Request, files: list[UploadFile | str] = File(...),
                db: Session = Depends(get_db)):
    found = tech_links.find(db, token)
    if found is None:
        return _gone(request)
    link, ro, tech = found
    files = [f for f in files if not isinstance(f, str) and ((f.filename or "").strip() or (f.size or 0) > 0)]
    rows = []
    for upload in files[:6]:
        data = await upload.read(MAX_BYTES + 1)
        kind = sniff(data[:16])
        if data and len(data) <= MAX_BYTES and kind is not None and kind != "application/pdf":
            name = (upload.filename or "photo").rsplit("/", 1)[-1][:150] or "photo"
            rows.append(RoAttachment(repair_order_id=ro.id, filename=f"{tech_links.first_name(tech)} - {name}"[:200],
                                     content_type=kind, size=len(data), data=data, visibility="internal",
                                     uploaded_by=tech_links.name_of(tech)[:64]))
    if not rows:
        return _back(request, token, problem="Pick a photo under 10 MB.")
    db.add_all(rows)
    db.commit()
    return _back(request, token, "photo")
