"""Mobile visit taps on the job page: On the way, I'm here, In progress, Done, each with an optional text.

A text goes on the same owner-approved reply path as the customer file's Send box (app.routes.dispatch):
queued once, and the messaging service sends it from the shop line only if nothing newer came in. Nothing is
texted unless the owner taps "Mark and text", after seeing (and editing) the words.
"""
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import customer_file, job_events, mobile_visits, ro_status_policy, snap_offer, website_alerts
from app.approval_links import mobile
from app.auth import get_current_user
from app.database import get_db
from app.models import RepairOrder

router = APIRouter()
STEP_ROLES = ("owner", "admin", "office", "tech")


def _back(ro_id: int, **flash) -> RedirectResponse:
    query = "&".join(f"{k}={quote(str(v)[:200])}" for k, v in flash.items() if v)
    return RedirectResponse(f"/ro/{ro_id}{'?' + query if query else ''}#mobile", status_code=303)


def newest_message_id(phone: str, fetch=None) -> str | None:
    """The newest text or call in the customer's Quo thread, so an update never goes out over a newer one."""
    number = mobile(phone)
    if number is None:
        return None
    thread, problem = (fetch or customer_file._bridge)("/conversation", number[-10:])
    if problem is not None:
        return None
    messages = (thread or {}).get("messages") or []
    return (messages[-1] or {}).get("id") if messages else None


@router.post("/{ro_id}/mobile")
def set_mobile(request: Request, ro_id: int, on: str = Form(default=""), db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if user.role not in STEP_ROLES:
        raise HTTPException(403, "Your login can't change this job.")
    ro = db.get(RepairOrder, ro_id)
    if ro is None:
        raise HTTPException(404, "Job not found.")
    mobile_visits.set_mobile(db, ro, on == "1", user.username or "staff")
    db.commit()
    return _back(ro_id)


@router.post("/{ro_id}/mobile-step")
def mobile_step(request: Request, ro_id: int, step: str = Form(...), action: str = Form(default="mark"),
                text: str = Form(default=""), offer_snap: str = Form(default=""), db: Session = Depends(get_db)):
    from app.routes.dispatch import COMPOSE_ROLES, _commit_send, queue_owner_text

    user = get_current_user(request, db)
    if user.role not in STEP_ROLES:
        raise HTTPException(403, "Your login can't change this job.")
    if step not in mobile_visits.STEPS:
        raise HTTPException(422, "Unknown step.")
    ro = db.query(RepairOrder).filter(RepairOrder.id == ro_id).with_for_update().first()
    if ro is None:
        raise HTTPException(404, "Job not found.")
    if not ro_status_policy.is_open(ro) and not (step == mobile_visits.BACK and ro.status == "delivered"):
        raise HTTPException(409, "This job is closed.")
    actor = user.username or "staff"
    mobile_visits.record(db, ro, step, actor)
    if not mobile_visits.state(db, ro)["mobile"]:
        mobile_visits.set_mobile(db, ro, True, actor)  # tapping a step on a job means it is mobile

    # Move the job itself where its own rules allow; otherwise say why it stayed put.
    job_note, moved = "", None
    target = mobile_visits.JOB_STATUS.get(step)
    if target and ro.status != target:
        blocked = ro_status_policy.status_error(ro, target, user.role)
        if blocked:
            job_note = blocked[1]
        else:
            ro.status, moved = target, target
            website_alerts.close_for_job(db, ro, actor, f"mobile visit: {step}")

    texted, text_note = False, ""
    if action == "text" and step in mobile_visits.TEXT_STEPS:
        words = (text or "").strip() or mobile_visits.default_text(ro, step)
        words = snap_offer.add(words, snap_offer.checked(offer_snap))[:1500]
        if user.role not in COMPOSE_ROLES:
            text_note = "Your login can't text customers, so no text went out."
        elif not (ro.customer and ro.customer.phone):
            text_note = "This customer has no phone number on file, so no text went out."
        else:
            newest = newest_message_id(ro.customer.phone)
            if not newest:
                text_note = "The latest texts couldn't be checked, so no text went out. Text them from Quo."
            else:
                try:
                    queue_owner_text(db, user, ro.customer.phone, words, newest, answers_open=False)
                    texted = True
                except HTTPException as exc:
                    text_note = f"{exc.detail} No text went out."
    if texted:
        _commit_send(db)
    else:
        db.commit()
    if moved:
        job_events.fire(db, ro, moved)
        db.commit()
    return _back(ro_id, mobile_done=step, texted="1" if texted else "", text_note=text_note, job_note=job_note)


@router.post("/{ro_id}/mobile-undo")
def mobile_undo(request: Request, ro_id: int, db: Session = Depends(get_db)):
    """Clears the latest tap, for a time tapped by mistake. Texts already sent stay sent."""
    user = get_current_user(request, db)
    if user.role not in STEP_ROLES:
        raise HTTPException(403, "Your login can't change this job.")
    ro = db.query(RepairOrder).filter(RepairOrder.id == ro_id).with_for_update().first()
    if ro is None:
        raise HTTPException(404, "Job not found.")
    cleared = mobile_visits.undo(db, ro, user.username or "staff")
    db.commit()
    return _back(ro_id, mobile_undone=cleared or "")
