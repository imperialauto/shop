import math
from html import escape
from fastapi import APIRouter, Request, Depends, Form, HTTPException, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from app import staff_guide
from app import job_stage
from app.ro_status_policy import CLOSED_STATUSES
from app.templating import Jinja2Templates
from sqlalchemy.orm import Session
from sqlalchemy import func
from app.database import get_db
from app.models import RepairOrder, Customer, Vehicle, User, LineItem, Communication, PartsOrder
from app.auth import get_current_user
from app import job_flags
from app import tags, approval_links, customer_file, ro_delete, cycle_time, customer_followups, estimate_pdf, job_closeout, job_events, line_changes, next_action, ro_status_policy, snap_offer, website_alerts
from app import canned_jobs
from app.dispatch_model import DispatchAudit, DispatchItem, DispatchOutbound
from app.sending_pause import DASHBOARD_REPLY, is_paused
from app.routes import local_node
from app import parts_tracking, po_numbers
from urllib.parse import quote, urlencode
import os, secrets
from datetime import datetime, timezone

router = APIRouter()
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "..", "templates"))

COMMON_CONCERNS = [
    "Check engine light on",
    "No start / hard start",
    "Oil leak",
    "Transmission slipping",
    "Overheating",
    "Brake inspection",
    "Suspension noise",
    "AC not cooling",
    "Exhaust smoke",
    "DPF / DEF issue",
    "Turbo noise / no boost",
    "Glow plug issue",
    "Fuel system concern",
    "State inspection",
    "Oil change / PM service",
]

RO_STATUSES = [
    ("intake", "Intake"),
    ("diagnosing", "Diagnosing"),
    ("waiting_parts", "Parts ordered"),
    ("in_progress", "In Progress"),
    ("waiting_approval", "Waiting Approval"),
    ("approval_received", "Approval Received"),
    ("complete", "Complete"),
    ("delivered", "Picked up"),
    ("cancelled", "Closed, not going ahead"),
]


def workers(db):
    """Active logins that can be assigned a job. Office logins don't work on vehicles."""
    return [u for u in db.query(User).order_by(User.full_name, User.username).all()
            if u.role in ("tech", "owner", "admin") and u.is_active is not False]


def require_user(request, db):
    try:
        return get_current_user(request, db)
    except HTTPException:
        return None


def get_next_action(ro, open_parts_count=0, has_unpaid_invoice=False):
    if ro.status == "intake":
        return "Needs diagnosis assigned"
    if ro.status == "diagnosing":
        return "Diagnosis in progress"
    if ro.status == "waiting_parts":
        return f"Waiting on {open_parts_count} part(s)" if open_parts_count else "Review parts readiness"
    if ro.status == "in_progress":
        return "Repair in progress"
    if ro.status == "waiting_approval":
        return "Review signed scope before work" if ro.signed_at else "Waiting on customer signature"
    if ro.status == "complete":
        return "Review payment balance" if has_unpaid_invoice else "Review pickup"
    return {"delivered": "Picked up", "cancelled": "Closed"}.get(ro.status, "Review job")


@router.get("/board", response_class=HTMLResponse)
def board_view(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    ros = db.query(RepairOrder).filter(RepairOrder.status.notin_(CLOSED_STATUSES)).order_by(RepairOrder.created_at.asc()).all()
    ids = [ro.id for ro in ros]
    counts = dict(db.query(PartsOrder.repair_order_id, func.count(PartsOrder.id)).filter(PartsOrder.repair_order_id.in_(ids), PartsOrder.status == "ordered").group_by(PartsOrder.repair_order_id).all()) if ids else {}
    columns = {key: [] for key, _ in RO_STATUSES if key not in CLOSED_STATUSES}
    for ro in ros:
        step = next_action.for_job(db, ro, user.role)  # same answer as the job page, one source
        ro.next_action = f"{step['who']}: {step['title']}" if step else get_next_action(ro, counts.get(ro.id, 0), any(i.status != "paid" for i in ro.invoices))
        columns.setdefault(ro.status, []).append(ro)
    return templates.TemplateResponse("repair_orders/board.html", {"request": request, "user": user, "columns": columns, "statuses": RO_STATUSES})


def _job_number(search: str) -> int:
    """A job number typed into the search box ("21" or "#21"), or 0."""
    text = (search or "").strip().lstrip("#")
    return int(text) if text.isdigit() and len(text) <= 9 else 0


PAGE_SIZE = 50  # jobs per page; "Show more" loads the next page under them


@router.get("/", response_class=HTMLResponse)
def list_ros(request: Request, db: Session = Depends(get_db), status: str = "open", search: str = "", page: int = 1):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)

    # A PO off a parts receipt (IAC-0021, IAC-PO-0021, PO 21...) goes straight to its job, open or closed. While the search
    # box is still being typed in (htmx), the job is listed instead, so "PO 2" doesn't jump before "PO 21" is done.
    po_job = po_numbers.parse(search)
    live = request.headers.get("HX-Request") == "true"
    if po_job and not live and db.get(RepairOrder, po_job) is not None:
        return RedirectResponse(f"/ro/{po_job}?po_found={quote(po_numbers.for_job(po_job))}", status_code=303)

    from sqlalchemy.orm import selectinload
    query = db.query(RepairOrder).options(selectinload(RepairOrder.customer), selectinload(RepairOrder.vehicle),
                                          selectinload(RepairOrder.assigned_tech))
    if status == "open":
        query = query.filter(RepairOrder.status.notin_(CLOSED_STATUSES))
    elif status in dict(RO_STATUSES):
        query = query.filter(RepairOrder.status == status)
    if search:
        tagged = tags.matching(db, "job", search) | {
            ro_id for (ro_id,) in db.query(RepairOrder.id).filter(
                RepairOrder.customer_id.in_(tags.matching(db, "customer", search) or [0]))}
        found = ((Customer.first_name.ilike(f"%{search}%")) |
                 (Customer.last_name.ilike(f"%{search}%")) |
                 (Customer.fleet_name.ilike(f"%{search}%")) |
                 (RepairOrder.id.in_(tagged or [0])) |
                 (RepairOrder.id == _job_number(search)))
        if live and po_job:
            found = found | (RepairOrder.id == po_job)
        query = query.join(Customer).filter(found)

    page = max(1, page)
    rows = query.order_by(RepairOrder.created_at.desc(), RepairOrder.id.desc()).offset(
        (page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1).all()
    ros, more = rows[:PAGE_SIZE], len(rows) > PAGE_SIZE
    next_page = urlencode({"status": status, "search": search, "page": page + 1}) if more else None
    return templates.TemplateResponse("repair_orders/list.html", {
        "request": request, "user": user, "ros": ros, "job_tags": tags.names_for(db, "job", [r.id for r in ros]),
        "status_filter": status, "search": search, "statuses": RO_STATUSES, "page": page, "next_page": next_page,
    })


@router.get("/new", response_class=HTMLResponse)
def new_ro_form(request: Request, customer_id: int = None, vehicle_id: int = None, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    customers = db.query(Customer).order_by(Customer.last_name).all()
    vehicles = []
    if customer_id:
        vehicles = db.query(Vehicle).filter(Vehicle.customer_id == customer_id).all()
    techs = workers(db)
    return templates.TemplateResponse("repair_orders/form.html", {
        "request": request, "user": user, "ro": None,
        "customers": customers, "vehicles": vehicles, "techs": techs,
        "selected_customer_id": customer_id, "selected_vehicle_id": vehicle_id,
        "common_concerns": COMMON_CONCERNS,
    })


@router.post("/new")
def create_ro(
    request: Request,
    db: Session = Depends(get_db),
    customer_id: int = Form(...),
    vehicle_id: int = Form(...),
    assigned_tech_id: int = Form(None),
    concern: str = Form(""),
    mileage_in: int = Form(None),
):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    vehicle = db.get(Vehicle, vehicle_id)
    if db.get(Customer, customer_id) is None or vehicle is None:
        raise HTTPException(404, "Customer or vehicle not found.")
    if vehicle.customer_id != customer_id:  # same check as the assistant's open_job
        raise HTTPException(422, "That vehicle belongs to another customer. Pick one of this customer's vehicles.")

    ro = RepairOrder(
        customer_id=customer_id,
        vehicle_id=vehicle_id,
        assigned_tech_id=assigned_tech_id or None,
        concern=concern or None,
        mileage_in=mileage_in,
        public_token=secrets.token_urlsafe(32),
    )
    db.add(ro)
    db.commit()
    db.refresh(ro)
    return RedirectResponse(f"/ro/{ro.id}", status_code=302)


def _trip_note(request: Request, ro_id: int) -> str | None:
    """The one-time note after a Port to port tap, shown only on the job it was for."""
    note = request.session.get("trip_note")
    if isinstance(note, dict) and note.get("ro") == ro_id:
        request.session.pop("trip_note", None)
        return str(note.get("note") or "")[:200] or None
    return None


@router.get("/{ro_id}", response_class=HTMLResponse)
def view_ro(request: Request, ro_id: int, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    ro = db.query(RepairOrder).filter(RepairOrder.id == ro_id).first()
    if not ro:
        raise HTTPException(status_code=404)
    techs = workers(db)
    subtotal = sum(li.total for li in ro.line_items if li.billable)
    # Private sourcing context stays on the existing RO screen rather than a
    # second disconnected estimating system.
    sourced_parts = db.query(PartsOrder).filter(
        PartsOrder.repair_order_id == ro.id,
    ).order_by(PartsOrder.id.desc()).all()
    # Pull all communications for this customer (across all ROs), sorted oldest→newest
    comms = (
        db.query(Communication)
        .filter(Communication.customer_id == ro.customer_id)
        .order_by(Communication.created_at.asc())
        .all()
    )
    from app import job_texts  # the read-only "Texts with ..." card
    from app import uhaul  # U-Haul jobs: no customer approval text, Snap or deposit
    uhaul_job = uhaul.for_job(db, ro.id)
    from app import part_images
    part_pics = part_images.for_job(db, ro, sourced_parts)
    from app import port_times  # Port to port card on mobile jobs
    from app import tech_links  # techs' companies in the dropdown, and the Text job link button
    tech_contacts = tech_links.contacts(db)
    return templates.TemplateResponse("repair_orders/detail.html", {
        "tech_contacts": tech_contacts, "tech_label": tech_links.label, "tech_link_on": tech_links.ready(db),
        "tech_link": _tech_link_card(db, request, ro, user, tech_contacts),
        "uhaul_job": uhaul_job,
        "trip": port_times.card(db, ro) if uhaul_job is None else None,
        "trip_note": _trip_note(request, ro.id),
        "request": request, "user": user, "ro": ro, "techs": techs,
        "statuses": ro_status_policy.manual_status_options(ro, user.role, RO_STATUSES),
        "deposit_override_ok": ro_status_policy.deposit_override_ok(ro, user.role),
        "job_stage": job_stage.label(ro), "subtotal": subtotal, "comms": comms,
        "sourced_parts": sourced_parts,
        "part_pics": part_pics,
        "sourced_pics": part_images.for_parts(sourced_parts, ro, part_pics),
        "texts": job_texts.for_job(db, ro),
        "next_step": next_action.for_job(db, ro, user.role),
        "tag_list": tags.names_for(db, "job", [ro.id]).get(ro.id, []), "tag_known": tags.known(db),
        "customer_tag_list": tags.names_for(db, "customer", [ro.customer_id]).get(ro.customer_id, []),
        "timeline": cycle_time.for_job(db, ro) if user.role in ("owner", "admin") else None,
        "open_invoice": next((i for i in ro.invoices if i.status != "void"), None),
        "ai_review": local_node.job_panel(db, ro),
        "attachments": _evidence().attachments_for(db, ro.id),
        "customer_link": __import__("app.routes.customer_link", fromlist=["card"]).card(db, ro, user.role)
        if uhaul_job is None else None,
        "inspection": _evidence().inspection_for(db, ro.id),
        "job_media": _evidence().job_media(db, ro) if uhaul_job is None else [],
        "job_report": _job_report_card(db, ro, user.role) if uhaul_job is None else None,
        **_checklist_context(ro),
        "area_slug": _evidence().area_slug,
        "conditions": _evidence().CONDITIONS,
        "can_text_link": user.role in SENDERS and uhaul_job is None,
        "progress": _evidence().progress(ro),
        "offsite_estimate": customer_followups.offsite_estimate_at(db, ro.id) is not None,
        "delete_blockers": ro_delete.blockers(ro) if user.role == "owner" else None,
        "deposits": _deposits().summary(ro) if user.role != "tech" and uhaul_job is None else None,
        "deposit_methods": _deposit_methods() if user.role in ("owner", "admin", "office") else [],
        "deposit_method_labels": _method_labels(),
        "today": _today(),
        "changes": line_changes.summary(ro),
        "has_changes": line_changes.has_changes(ro),
        "closeout_problem": job_closeout.problem(ro),
        "flags": job_flags.for_job(db, ro),
        "parts_card": parts_tracking.card(db, ro, user.role),
        "receipts_card": _receipts().card(db, ro, user.role),
        "scans_card": __import__("app.scan_reports", fromlist=["card"]).card(db, ro, user.role),
        "scan_when": __import__("app.scan_reports", fromlist=["when"]).when,
        "canned_jobs": canned_jobs.menu(),
        "approval_send": _approval_send(db, ro, user),
        "job_timer": _job_timer().for_job(db, ro, user),
        "recommended": _recommended().for_job(db, ro) if ro.status not in ("delivered", "cancelled") else [],
    })


def _job_report_card(db: Session, ro: RepairOrder, role: str) -> dict:
    """The Repair report card: tech notes, tests and next steps on the customer's link and invoice."""
    from app import customer_links, job_report
    notes = customer_links.settings(db, ro.id)["photo_notes"]
    return job_report.card(db, ro, role, _evidence().attachments_for(db, ro.id), notes)


def _stop_clock(db: Session, ro: RepairOrder, actor: str) -> None:
    from app import shop_board

    shop_board.stop_clock_when_finished(db, ro, actor)


def _recommended():
    from app import recommended_service

    return recommended_service


def _receipts():
    from app import parts_receipts

    return parts_receipts


def _job_timer():
    from app import job_timer

    return job_timer


def _deposits():
    from app import job_deposits
    return job_deposits


def _deposit_methods():
    from app.routes.invoices import METHOD_LABELS, enabled_methods
    return [(m, METHOD_LABELS[m]) for m in enabled_methods()]


def _method_labels():
    from app.routes.invoices import METHOD_LABELS
    return METHOD_LABELS


def _today():
    from datetime import datetime as _dt
    from app.routes.invoices import _shop_day
    return _shop_day(_dt.utcnow()).isoformat()


def _checklist_context(ro) -> dict:
    """The job's inspection checklist by vehicle (app/inspection_checklists.py)."""
    from app import inspection_checklists
    checklist = inspection_checklists.for_job(ro)
    return {"inspection_areas": checklist["items"], "checklist": checklist,
            "checklist_choices": [(c["key"], c["name"]) for c in inspection_checklists.choices_for(ro)]}


def _evidence():
    from app.routes import ro_evidence  # imports require_user from here
    return ro_evidence


@router.post("/{ro_id}/update-status")
def update_status(
    request: Request,
    ro_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    status: str = Form(...),
    deposit_override: str = Form(default=""),
):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    # Lock the job row so a double tap can't both read the old status and send the pickup text twice.
    ro = db.query(RepairOrder).filter(RepairOrder.id == ro_id).with_for_update().first()
    if not ro:
        raise HTTPException(status_code=404)

    if status not in dict(RO_STATUSES):
        raise HTTPException(status_code=422, detail="Unknown status.")
    override = deposit_override == "1" and user.role == "owner" and status == "waiting_parts"
    overridden = override and ro_status_policy.deposit_override_ok(ro, user.role)
    blocked = ro_status_policy.status_error(ro, status, user.role, deposit_override=override)
    if blocked:
        code, reason = blocked
        raise HTTPException(status_code=code, detail=reason)
    if overridden:
        from app.dispatch_model import DispatchAudit
        db.add(DispatchAudit(item_id=None, actor=(user.username or "owner")[:64], action="parts_without_deposit",
                             detail=f"job {ro.id} {ro.status} -> waiting_parts with no deposit on file (owner override)"[:255]))
    prev_status = ro.status
    ro.status = status
    if status == "cancelled" and prev_status != "cancelled":
        job_closeout.not_going_ahead(db, ro, user.username)
    if status != "intake":
        website_alerts.close_for_job(db, ro, user.username, f"job moved to {status}")
    _stop_clock(db, ro, user.username)  # finished or closed: the work clock stops with it
    db.commit()
    if status != prev_status:
        job_events.fire(db, ro, status)
        db.commit()

    back = request.query_params.get("back")
    return RedirectResponse({"my-day": "/my-day", "home": "/dashboard"}.get(back, f"/ro/{ro_id}"), status_code=302)


@router.get("/{ro_id}/estimate.pdf")
def estimate_pdf_download(request: Request, ro_id: int, db: Session = Depends(get_db)):
    """The job's estimate as a PDF, opened in the browser so it can be printed. Read only."""
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role not in ("owner", "admin", "office"):
        raise HTTPException(403, "Office access required.")
    ro = db.get(RepairOrder, ro_id)
    if ro is None:
        raise HTTPException(404)
    return Response(estimate_pdf.build(ro), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{estimate_pdf.filename(ro)}"',
                             "Cache-Control": "no-store"})


@router.post("/{ro_id}/request-approval")
def request_approval(request: Request, ro_id: int, db: Session = Depends(get_db),
                     offer_snap: str = Form(default="")):
    """Ask for approval.

    Owner or admin: texts the customer their approval link now from the shop line. The press is
    the owner's yes, so there is no second YES text, and the text is logged on the job.
    Office staff: marks undecided lines as waiting on the customer and queues the text for the
    owner's YES. Nothing is sent from here for them.
    """
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    ro = db.get(RepairOrder, ro_id)
    if not ro:
        raise HTTPException(status_code=404)
    _refuse_stale_assist_draft(db, ro, user)
    if user.role in SENDERS:
        return _send_link(db, ro, user, offer_snap)
    fresh = [li for li in ro.line_items if li.approval is None]
    for li in fresh:
        li.approval = "pending"
    if fresh:
        # Work already under way keeps its column; only a job still before approval moves.
        if line_changes.can_reask(ro.status):
            ro.status = "waiting_approval"
        website_alerts.close_for_job(db, ro, user.username, "approval requested")
    db.commit()
    link = "none"
    phone = approval_links.mobile(ro.customer.phone)
    if phone is None:
        link = "no_phone"
    elif any(li.approval == "pending" for li in ro.line_items):
        thread, problem = customer_file._bridge("/conversation", phone[-10:])
        if problem:
            link = "unavailable"
        else:
            messages = thread.get("messages") or []
            newest = messages[-1].get("id") if messages else "none"
            item = approval_links.queue(db, ro, newest or "none", user.username,
                                       offer_snap=snap_offer.checked(offer_snap))
            db.commit()
            link = f"queued{item.id}"
    staff_guide.mark_done(db, user, "quote")
    return RedirectResponse(f"/ro/{ro_id}?asked={len(fresh)}&link={link}", status_code=302)


SENDERS = ("owner", "admin")


def _refuse_stale_assist_draft(db: Session, ro: RepairOrder, user):
    """Ask Imperial: no approval text goes out (owner send, office queue or Text link now) while
    this job's estimate draft is out of date. No-op when Ask Imperial is off."""
    from app import assist
    blocked = assist.send_blocked(db, ro, user)
    if blocked:
        raise HTTPException(status_code=409, detail=blocked)


def _approval_send(db: Session, ro: RepairOrder, user) -> dict | None:
    """The newest approval text's real state and the link to copy, for the owner's job page."""
    if user.role not in SENDERS:
        return None
    try:
        last = approval_links.last_send(db, ro)
    except Exception:  # the job page still loads
        db.rollback()
        last = None
    return {"last": last, "sign_link": approval_links.sign_link(ro)}


def _send_link(db: Session, ro: RepairOrder, user, offer_snap: str, resend: bool = False):
    asked = sum(1 for li in ro.line_items if li.approval is None)
    state, item = approval_links.send_now(db, ro, user.username, user.id, offer_snap=snap_offer.checked(offer_snap),
                                          resend=resend,
                                          audit_detail=f"owner pressed Send it again, job {ro.id}" if resend else None)
    if state in ("sending", "already") and item is not None:
        state = f"{state}{item.id}"
    return RedirectResponse(f"/ro/{ro.id}?asked={asked}&link={state}#line-items", status_code=303)


@router.post("/{ro_id}/text-link-now")
def text_link_now(request: Request, ro_id: int, db: Session = Depends(get_db), offer_snap: str = Form(default="")):
    """The owner's own button: texts the customer their one approval link from the shop line.

    Pressing it is the owner's yes, so there is no second YES text. It goes out through the same
    send path as a reply approved on the dashboard, which still refuses if the customer has
    texted since the button was pressed.
    """
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role not in SENDERS:
        raise HTTPException(403, "Only the owner can text the customer from here.")
    ro = db.get(RepairOrder, ro_id)
    if not ro:
        raise HTTPException(status_code=404)
    _refuse_stale_assist_draft(db, ro, user)
    return _send_link(db, ro, user, offer_snap)


@router.post("/{ro_id}/resend-link")
def resend_link(request: Request, ro_id: int, db: Session = Depends(get_db), offer_snap: str = Form(default="")):
    """The owner's "Send it again": texts the approval link even though an earlier one shows as sent
    (for when it never reached them). Never doubles a text the shop line is still sending."""
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role not in SENDERS:
        raise HTTPException(403, "Only the owner can text the customer from here.")
    ro = db.get(RepairOrder, ro_id)
    if not ro:
        raise HTTPException(status_code=404)
    if ro.status in ("delivered", "cancelled"):
        raise HTTPException(409, "This job is closed.")
    _refuse_stale_assist_draft(db, ro, user)
    return _send_link(db, ro, user, offer_snap, resend=True)


IN_PERSON_SOURCES = {"in_person": "in person", "phone": "by phone"}


@router.post("/{ro_id}/approve-in-person")
async def approve_in_person(request: Request, ro_id: int, db: Session = Depends(get_db)):
    """Records that the customer approved chosen lines face to face or on a call.
    Texts nobody. The line keeps who recorded it and how, so it never reads as a link approval."""
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role not in ("owner", "admin", "office"):
        raise HTTPException(403, "Office access required.")
    ro = db.get(RepairOrder, ro_id)
    if not ro:
        raise HTTPException(status_code=404)
    form = await request.form()
    source = form.get("source", "")
    if source not in IN_PERSON_SOURCES:
        return RedirectResponse(f"/ro/{ro_id}?approve_error=how", status_code=303)
    try:
        wanted = {int(v) for v in form.getlist("line_ids")}
    except ValueError:
        return RedirectResponse(f"/ro/{ro_id}?approve_error=lines", status_code=303)
    chosen = [li for li in ro.line_items if li.id in wanted and li.approval != "approved"]
    if not chosen or len(chosen) != len(wanted):
        return RedirectResponse(f"/ro/{ro_id}?approve_error=lines", status_code=303)
    invoiced = any(inv.status != "void" for inv in ro.invoices)
    if invoiced and any(li.approval is not None for li in chosen):
        # The invoice was built without these lines; approving them now would leave it short.
        return RedirectResponse(f"/ro/{ro_id}?approve_error=invoiced", status_code=303)
    now = datetime.now(timezone.utc)
    for li in chosen:
        li.approval, li.decided_at = "approved", now
        li.approval_source, li.approval_recorded_by = source, user.username[:64]
    if not any(li.approval == "pending" for li in ro.line_items):
        if ro.status in ("intake", "diagnosing", "waiting_approval"):
            ro.status = "approval_received"
        # Nothing is left for the customer to answer, so the queued approval text must not go out.
        approval_links.close_for(db, ro, actor=user.username, action="approved_in_person")
    line_changes.answered(ro)
    db.commit()
    return RedirectResponse(f"/ro/{ro_id}?approved_in_person={len(chosen)}", status_code=303)


@router.post("/{ro_id}/close-out")
async def close_out_job(request: Request, ro_id: int, db: Session = Depends(get_db)):
    """Owner: done (and picked up) in one step for work agreed in person. Texts nobody."""
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role != "owner":
        raise HTTPException(403, "Only the owner can close out a job this way.")
    ro = db.query(RepairOrder).filter(RepairOrder.id == ro_id).with_for_update().first()
    if not ro:
        raise HTTPException(404)
    form = await request.form()
    try:
        ids = [int(v) for v in form.getlist("line_ids")]
    except ValueError:
        raise HTTPException(422, "Pick the items from the list.") from None
    try:
        job_closeout.close_out(db, ro, user.username, ids, picked_up=form.get("picked_up") == "1",
                               source=form.get("source", "in_person"), note=str(form.get("note", ""))[:200])
    except job_closeout.CloseOutError as exc:
        raise HTTPException(exc.status, exc.message) from None
    _stop_clock(db, ro, user.username)
    db.commit()
    return RedirectResponse(f"/ro/{ro_id}?closed_out={ro.status}", status_code=303)


@router.post("/{ro_id}/estimate-location")
def set_estimate_location(request: Request, ro_id: int, offsite: str = Form(""), db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if user.role not in ("owner", "admin", "office"):
        raise HTTPException(403, "Only office staff can change the estimate follow-up location.")
    if db.get(RepairOrder, ro_id) is None:
        raise HTTPException(404, "Repair order not found.")
    db.add(DispatchAudit(actor=user.username, action="followup_offsite_estimate" if offsite == "yes"
                         else "followup_vehicle_present", detail=str(ro_id)))
    db.commit()
    return RedirectResponse(f"/ro/{ro_id}#line-items", status_code=303)


TECH_LINK_SENDERS = ("owner", "admin", "office")


def _tech_link_card(db: Session, request: Request, ro: RepairOrder, user, contacts: dict) -> dict | None:
    """The job page's "Text job link" line under the Tech dropdown, or None when it doesn't apply."""
    from app import tech_links
    if user.role not in TECH_LINK_SENDERS or not tech_links.ready(db) or ro.assigned_tech is None:
        return None
    tech = ro.assigned_tech
    if tech.role != "tech":
        return None
    note = request.session.get("tech_link_note")
    if isinstance(note, dict) and note.get("ro") == ro.id:
        request.session.pop("tech_link_note", None)
    else:
        note = None
    return {"name": tech_links.first_name(tech), "problem": tech_links.why_not(db, ro, tech),
            "has_cell": bool(contacts.get(tech.id) and contacts[tech.id].phone),
            "latest": tech_links.latest(db, ro), "note": note, "paused": is_paused(db)}


@router.post("/{ro_id}/text-tech-link")
def text_tech_link(request: Request, ro_id: int, db: Session = Depends(get_db)):
    """Texts the job's tech a private link to this one job, from the shop line. Pressing it is the yes."""
    from app import tech_links
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role not in TECH_LINK_SENDERS:
        raise HTTPException(403, "Only the office can text a tech from here.")
    ro = db.get(RepairOrder, ro_id)
    if not ro:
        raise HTTPException(status_code=404)
    tech = ro.assigned_tech
    try:
        link, url = tech_links.queue_text(db, ro, tech, user.username)
        db.commit()
        note = {"ro": ro.id, "ok": True, "url": url,
                "said": f"Job link queued to text {tech_links.first_name(tech)} from the shop line."}
    except ValueError as exc:
        db.rollback()
        note = {"ro": ro.id, "ok": False, "said": str(exc)[:200]}
    request.session["tech_link_note"] = note
    return RedirectResponse(f"/ro/{ro_id}#tech", status_code=303)


@router.post("/{ro_id}/assign")
def assign(request: Request, ro_id: int, db: Session = Depends(get_db), assigned_tech_id: str = Form("")):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    ro = db.get(RepairOrder, ro_id)
    if not ro:
        raise HTTPException(status_code=404)
    if assigned_tech_id == "add":  # "+ Add a tech" in the dropdown
        return RedirectResponse("/settings#team" if user.role == "owner" else f"/ro/{ro_id}", status_code=303)
    if assigned_tech_id:
        worker = db.get(User, int(assigned_tech_id)) if assigned_tech_id.isdigit() else None
        if worker is None or worker not in workers(db):
            raise HTTPException(status_code=422, detail="Choose someone who works on vehicles.")
        ro.assigned_tech_id = worker.id
    else:
        ro.assigned_tech_id = None
    db.commit()
    if request.query_params.get("back") == "my-day":
        return RedirectResponse("/my-day", status_code=302)
    return RedirectResponse(f"/ro/{ro_id}", status_code=302)


@router.post("/{ro_id}/update-notes")
def update_notes(request: Request, ro_id: int, db: Session = Depends(get_db), tech_notes: str = Form("")):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    ro = db.query(RepairOrder).filter(RepairOrder.id == ro_id).first()
    if not ro:
        raise HTTPException(status_code=404)
    ro.tech_notes = tech_notes
    db.commit()
    return RedirectResponse(f"/ro/{ro_id}", status_code=302)


@router.post("/{ro_id}/add-line-item")
def add_line_item(
    request: Request,
    ro_id: int,
    db: Session = Depends(get_db),
    description: str = Form(...),
    item_type: str = Form("labor"),
    quantity: float = Form(1.0),
    unit_price: float = Form(0.0),
    part_link: str = Form(""),
):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    ro = db.query(RepairOrder).filter(RepairOrder.id == ro_id).first()
    if not ro:
        raise HTTPException(404, "Job not found.")
    if ro_status_policy.lines_locked(ro):
        return RedirectResponse(f"/ro/{ro_id}?line_error=closed#line-items", status_code=303)
    pic_note = ""
    if not description.strip():
        return RedirectResponse(f"/ro/{ro_id}?line_error=description#line-items", status_code=303)
    # "nan" and "inf" parse as numbers and would turn the invoice total into NaN.
    if not (math.isfinite(quantity) and math.isfinite(unit_price) and math.isfinite(quantity * unit_price)):
        return RedirectResponse(f"/ro/{ro_id}?line_error=amount#line-items", status_code=303)
    unit_price = round(unit_price, 2)  # whole cents, so lines, subtotal and PDF agree
    invoice = next((inv for inv in ro.invoices if inv.status != "void"), None)
    if item_type == "discount":
        # The amount off, typed as a plain number (75 or -75 both mean $75 off). Approved by the shop,
        # untaxed, and shown to the customer as money off rather than an item to approve.
        if invoice and (invoice.status != "draft" or invoice.customer_signed_at):
            return RedirectResponse(f"/ro/{ro_id}?line_error=invoiced#line-items", status_code=303)
        from app import discounts
        try:
            discounts.add(db, ro, description, abs(unit_price) * (quantity if quantity > 0 else 1), user.username)
        except discounts.DiscountError as exc:
            reason = "discount_too_big" if str(exc) == "too_big" else "amount"
            return RedirectResponse(f"/ro/{ro_id}?line_error={reason}#line-items", status_code=303)
    else:
        # A misc line may still carry a negative price; nothing else may be negative.
        if not (quantity > 0) or (unit_price < 0 and item_type != "misc"):
            return RedirectResponse(f"/ro/{ro_id}?line_error=amount#line-items", status_code=303)
        if invoice and (invoice.status != "draft" or invoice.customer_signed_at):
            return RedirectResponse(f"/ro/{ro_id}?line_error=invoiced#line-items", status_code=303)
        li = LineItem(
            repair_order_id=ro_id,
            description=description.strip(),
            item_type=item_type,
            quantity=quantity,
            unit_price=unit_price,
        )
        if item_type == "part" and part_link.strip():
            li.part_link, li.part_image_url, pic_note = part_picture(part_link)
        db.add(li)
        db.flush()
    if invoice:  # a draft invoice keeps up with the job, so a late line is billed
        from app.routes.invoices import refresh_draft
        db.refresh(ro)
        refresh_draft(db, invoice, ro)
    db.commit()
    query = "&".join(q for q in ("line_added=invoice" if invoice else "", f"pic={pic_note}" if pic_note else "") if q)
    return RedirectResponse(f"/ro/{ro_id}" + (f"?{query}#line-items" if query else ""), status_code=302)


def part_picture(link: str) -> tuple[str | None, str | None, str]:
    """(part_link, part_image_url, note) for a pasted product or picture link. Blank clears both.
    note is "" when a picture was found or cleared, "none" when the link is kept without a picture,
    "bad" when the link isn't usable (then nothing is kept)."""
    from app import part_images
    link = (link or "").strip()
    if not link:
        return None, None, ""
    clean = part_images.clean_image_url(link)
    if clean is None:
        return None, None, "bad"
    image = part_images.image_from_link(clean)
    return clean, image, "" if image else "none"


@router.post("/{ro_id}/recommendations/{line_id}/add")
def add_recommendation(request: Request, ro_id: int, line_id: int, db: Session = Depends(get_db)):
    """Copies a next recommended service from this car's earlier job onto this one, still needing approval."""
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    ro = db.query(RepairOrder).filter(RepairOrder.id == ro_id).first()
    if not ro:
        raise HTTPException(404, "Job not found.")
    if ro_status_policy.lines_locked(ro):
        return RedirectResponse(f"/ro/{ro_id}?line_error=closed#line-items", status_code=303)
    line = next((li for li in _recommended().for_job(db, ro) if li.id == line_id), None)
    if line is None:
        return RedirectResponse(f"/ro/{ro_id}#line-items", status_code=303)  # already added or removed
    invoice = next((inv for inv in ro.invoices if inv.status != "void"), None)
    if invoice and (invoice.status != "draft" or invoice.customer_signed_at):
        return RedirectResponse(f"/ro/{ro_id}?line_error=invoiced#line-items", status_code=303)
    _recommended().add_to_job(db, line, ro, user.username)
    if invoice:
        from app.routes.invoices import refresh_draft
        db.refresh(ro)
        refresh_draft(db, invoice, ro)
    db.commit()
    return RedirectResponse(f"/ro/{ro_id}#line-items", status_code=303)


def line_item_revision(li):
    """Bind an editor to the values it displayed, including approval state."""
    import hashlib
    import json
    values = [li.id, li.description, li.item_type, li.quantity, li.unit_price, li.approval]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def editable_line_item(db, ro_id, li_id, sent_ok=False):
    """The line, locked for the change. Lines already sent to the customer only where sent_ok (edits:
    the line goes back to waiting on them). Never on a finished or closed job, an invoiced job, a
    discount line or a line marked done."""
    li = db.query(LineItem).filter(
        LineItem.id == li_id, LineItem.repair_order_id == ro_id
    ).with_for_update().first()
    if li is None:
        raise HTTPException(404, "Line item not found.")
    if ro_status_policy.lines_locked(li.repair_order):
        raise HTTPException(409, ro_status_policy.LINES_LOCKED)
    if li.approval is not None and not sent_ok:
        raise HTTPException(409, "This item was already sent to the customer. Edit it instead, or the owner can remove it.")
    problem = line_changes.edit_problem(li)
    if problem and not (li.approval is None and li.completed_at and not sent_ok):
        raise HTTPException(problem.status, problem.message)
    return li


@router.get("/{ro_id}/edit-line-item/{li_id}", response_class=HTMLResponse)
def edit_line_item_page(request: Request, ro_id: int, li_id: int, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role not in ("owner", "admin", "office"):
        raise HTTPException(403, "Office access required.")
    li = editable_line_item(db, ro_id, li_id, sent_ok=True)
    from app import part_images
    return templates.TemplateResponse("repair_orders/edit_line_item.html", {
        "request": request, "user": user, "li": li,
        "ro_id": ro_id, "revision": line_item_revision(li),
        "picture": part_images.for_job(db, li.repair_order).get(li.id),
    })


@router.post("/{ro_id}/edit-line-item/{li_id}")
def edit_line_item(
    request: Request, ro_id: int, li_id: int, db: Session = Depends(get_db),
    description: str = Form(...), item_type: str = Form(...),
    quantity: float = Form(...), unit_price: float = Form(...),
    revision: str = Form(...), part_link: str = Form(""), part_link_shown: str = Form(""),
):
    """Saves a line. A line the customer was already asked about (waiting, approved or declined) goes
    back to waiting on them, with what they saw kept to show as "Changed". Nothing is texted."""
    import math

    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role not in ("owner", "admin", "office"):
        raise HTTPException(403, "Office access required.")
    description = description.strip()
    if not description or item_type not in ("labor", "part", "sublet", "misc"):
        raise HTTPException(422, "Enter a description and a valid item type.")
    if not math.isfinite(quantity) or not math.isfinite(unit_price) or quantity <= 0 or unit_price < 0:
        raise HTTPException(422, "Quantity must be positive and unit price must be zero or greater.")
    if not math.isfinite(quantity * unit_price):
        raise HTTPException(422, "The line total is too large.")
    picture = None
    if part_link_shown:  # the form had the box: a blank box clears the picture, an old form leaves it alone
        # Read the page before locking the line, so no lock is held while it loads.
        stored = db.query(LineItem.part_link, LineItem.part_image_url).filter(
            LineItem.id == li_id, LineItem.repair_order_id == ro_id).first()
        if stored is not None and part_link.strip() != (stored.part_link or stored.part_image_url or ""):
            picture = part_picture(part_link)
    li = editable_line_item(db, ro_id, li_id, sent_ok=True)
    if not secrets.compare_digest(revision, line_item_revision(li)):
        raise HTTPException(409, "This item changed after you opened it. Reload the editor before saving.")
    try:
        result = line_changes.revise(db, li, user.username, description=description, item_type=item_type,
                                     quantity=quantity, unit_price=unit_price)
    except line_changes.LineChangeError as exc:
        raise HTTPException(exc.status, exc.message) from None
    # The picture is shop-only, so changing it never sends the line back to the customer.
    pic_note = ""
    if picture is not None and li.item_type == "part":
        pic_note = picture[2]
        if pic_note != "bad":
            li.part_link, li.part_image_url = picture[0], picture[1]
    db.commit()
    notes = ["line_changed=back" if result["back_to_customer"] else "line_changed=restored" if result["restored"] else "",
             f"pic={pic_note}" if pic_note else ""]
    query = "&".join(n for n in notes if n)
    return RedirectResponse(f"/ro/{ro_id}{'?' + query if query else ''}#line-items", status_code=303)


@router.post("/{ro_id}/delete-line-item/{li_id}")
def delete_line_item(request: Request, ro_id: int, li_id: int, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role not in ("owner", "admin", "office"):
        raise HTTPException(403, "Office access required.")
    li = editable_line_item(db, ro_id, li_id)  # 409 once sent for approval or invoiced: records stay
    if li.completed_at:
        raise HTTPException(409, "This line is marked done. Reopen it first if it really should be removed.")
    db.delete(li)
    db.commit()
    return RedirectResponse(f"/ro/{ro_id}", status_code=302)


@router.post("/{ro_id}/remove-line/{li_id}")
def remove_sent_line(request: Request, ro_id: int, li_id: int, db: Session = Depends(get_db),
                     confirm: str = Form("")):
    """Owner-only removal of a line that was already sent for approval (waiting, approved or declined).

    Unsent lines keep the ordinary office delete. Nothing is sent to the customer. A line that is
    marked done, or any line on a job with an invoice, is never removed here, so a bill can't
    silently change. Every removal is written to the audit log with what the line was, and a line
    the customer approved or was asked about shows as "Removed" on their approval page until they
    next answer.
    """
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role != "owner":
        raise HTTPException(403, "Only the owner can remove a line that was sent for approval.")
    if confirm != "remove":
        raise HTTPException(422, "Confirm the removal to continue.")
    li = db.query(LineItem).filter(
        LineItem.id == li_id, LineItem.repair_order_id == ro_id
    ).with_for_update().first()
    if li is None:
        raise HTTPException(404, "Line item not found.")
    if ro_status_policy.lines_locked(li.repair_order):
        raise HTTPException(409, ro_status_policy.LINES_LOCKED)
    try:
        line_changes.remove_sent(db, li, user.username)
    except line_changes.LineChangeError as exc:
        raise HTTPException(exc.status, exc.message) from None
    db.commit()
    return RedirectResponse(f"/ro/{ro_id}?line_removed=1#line-items", status_code=303)


@router.get("/{ro_id}/vehicles", response_class=HTMLResponse)
def get_vehicles_for_customer(request: Request, ro_id: int, customer_id: int, db: Session = Depends(get_db)):
    """HTMX endpoint — returns vehicle options only to authenticated staff."""
    if not require_user(request, db):
        return RedirectResponse("/login", status_code=302)
    vehicles = db.query(Vehicle).filter(Vehicle.customer_id == customer_id).all()

    add_link = (
        f'<a href="/vehicles/new?customer_id={customer_id}&next=job" '
        f'class="btn-primary text-xs" style="white-space:nowrap; padding:6px 10px;">+ Add Vehicle</a>'
    )

    if not vehicles:
        return HTMLResponse(
            f'<div style="display:flex;gap:8px;align-items:center;">'
            f'<select name="vehicle_id" class="form-select" required>'
            f'<option value="">No vehicles on file — add one first</option>'
            f'</select>'
            f'{add_link}'
            f'</div>'
        )

    opts = '<option value="">Select vehicle…</option>'
    for v in vehicles:
        label = f"{v.year} {v.make} {v.model}"
        if v.engine:
            label += f" — {v.engine}"
        if v.license_plate:
            label += f" · {v.license_plate}"
        opts += f'<option value="{v.id}">{escape(label)}</option>'

    add_btn = (
        f'<a href="/vehicles/new?customer_id={customer_id}&next=job" '
        f'class="btn-secondary text-xs" style="white-space:nowrap; padding:6px 10px;">+ Add</a>'
    )
    return HTMLResponse(
        f'<div style="display:flex;gap:8px;align-items:center;">'
        f'<select name="vehicle_id" class="form-select" required style="flex:1;">{opts}</select>'
        f'{add_btn}'
        f'</div>'
    )


@router.post("/{ro_id}/delete")
def delete_ro(request: Request, ro_id: int, db: Session = Depends(get_db), confirm: str = Form("")):
    """Owner only. The owner types the job number to confirm. Sends nothing."""
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role != "owner":
        raise HTTPException(403, "Only the owner can delete a job.")
    ro = db.query(RepairOrder).filter(RepairOrder.id == ro_id).first()
    if not ro:
        raise HTTPException(404, "Job not found.")
    if confirm.strip().lstrip("#") != str(ro_id):
        raise HTTPException(422, f"Type the job number ({ro_id}) to confirm.")
    try:
        ro_delete.delete_repair_order(db, ro, actor=f"user:{user.id}")
    except ro_delete.DeleteRefused as refused:
        raise HTTPException(409, f"Job #{ro_id} was not deleted. {refused}")
    return RedirectResponse(f"/ro/?deleted={ro_id}", status_code=302)
