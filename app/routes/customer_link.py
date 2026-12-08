"""The job page's Customer link card: what the customer sees on their link, a note, a card-payment link,
photo captions, and making a new link. Office only. Texts nobody: staff copy the link and send it themselves."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import customer_links
from app.database import get_db
from app.models import RepairOrder
from app.routes.repair_orders import require_user

router = APIRouter()
OFFICE = ("owner", "admin", "office")


def _office(request: Request, db: Session):
    user = require_user(request, db)
    if user is None:
        return None
    if user.role not in OFFICE:
        raise HTTPException(403, "Only the office decides what the customer sees.")
    return user


def _back(ro_id: int, flag: str) -> RedirectResponse:
    return RedirectResponse(f"/ro/{ro_id}?link={flag}#customer-link", status_code=303)


def card(db: Session, ro, role: str) -> dict:
    """What the job page needs for the card. Techs don't get it: the link is the office's to hand out."""
    if role not in OFFICE:
        return None
    link = customer_links.settings(db, ro.id)
    return {"office": role in OFFICE, "settings": link, "url": customer_links.url(ro) if ro.public_token else "",
            "expires": customer_links.expires_on(ro), "labels": customer_links.SHOWS,
            "bill": customer_links.bill(ro)}


@router.post("/{ro_id}/customer-link")
async def save_link(request: Request, ro_id: int, db: Session = Depends(get_db)):
    user = _office(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    ro = db.get(RepairOrder, ro_id)
    if ro is None:
        raise HTTPException(404)
    if not customer_links.table_ready(db):
        return _back(ro_id, "needs-update")
    form = await request.form()
    shows = {key: form.get(f"show_{key}") == "on" for key in customer_links.SHOWS}
    notes = {}
    saved = customer_links.settings(db, ro_id)["photo_notes"]
    for key in form.keys():
        if key.startswith("caption_"):
            att_id = key.removeprefix("caption_")
            if att_id.isdigit():
                # Before or after (the repair report). A form without the pick keeps the photo's mark.
                stage = form.get(f"stage_{att_id}") if f"stage_{att_id}" in form else (saved.get(att_id) or {}).get("stage")
                notes[att_id] = {"caption": str(form.get(key) or ""), "area": str(form.get(f"area_{att_id}") or ""),
                                 "stage": str(stage or "")}
    try:
        customer_links.save(db, ro_id, user.username, shows=shows, top_note=str(form.get("top_note") or ""),
                            pay_link=str(form.get("pay_link") or ""), photo_notes=notes)
    except ValueError:
        db.rollback()
        return _back(ro_id, "bad-pay-link")
    db.commit()
    return _back(ro_id, "saved")


@router.post("/{ro_id}/customer-link/new")
def new_link(request: Request, ro_id: int, db: Session = Depends(get_db)):
    user = _office(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    ro = db.get(RepairOrder, ro_id)
    if ro is None:
        raise HTTPException(404)
    customer_links.new_token(db, ro)
    db.commit()
    return _back(ro_id, "new")
