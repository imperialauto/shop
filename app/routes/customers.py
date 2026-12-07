from fastapi import APIRouter, Request, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from app import staff_guide
from app.templating import Jinja2Templates
from sqlalchemy.orm import Session
from app.database import get_db
from app.models import Customer, LineItem, RepairOrder, Vehicle
from app.auth import get_current_user
from app import customer_file, name_finder, next_visit, quo_import, recommended_service, referrals, review_requests, tags
from datetime import datetime, timezone
from app.appointments import PHOENIX
import os, secrets

router = APIRouter()
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "..", "templates"))


def require_user(request: Request, db: Session):
    try:
        return get_current_user(request, db)
    except HTTPException:
        return None


PAGE_SIZE = 50  # customers per page; "Show more" loads the next page under them


@router.get("/", response_class=HTMLResponse)
def list_customers(request: Request, db: Session = Depends(get_db), search: str = "", type_filter: str = "all",
                   page: int = 1):
    """The customer list, a page at a time. The search box updates it as you type (htmx); a search is narrowed in
    the database and then checked by matches() exactly as before, so the same customers come up."""
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)

    from sqlalchemy import func, or_
    query = db.query(Customer)
    if type_filter == "fleet":
        query = query.filter(Customer.customer_type == "fleet")
    elif type_filter == "individual":
        query = query.filter(Customer.customer_type == "individual")
    query = query.order_by(Customer.last_name, Customer.id)
    page = max(1, page)
    start = (page - 1) * PAGE_SIZE
    if search.strip():
        tagged = tags.matching(db, "customer", search)
        narrowed = query.filter(or_(Customer.id.in_(tagged or [0]), _could_match(search)))
        found = [c for c in narrowed.all() if c.id in tagged or matches(c, search)]
        customers, more = found[start:start + PAGE_SIZE], len(found) > start + PAGE_SIZE
    else:
        rows = query.offset(start).limit(PAGE_SIZE + 1).all()
        customers, more = rows[:PAGE_SIZE], len(rows) > PAGE_SIZE
    ids = [c.id for c in customers]
    counts = {"vehicles": {}, "jobs": {}}
    if ids:  # two counts for the page instead of two queries per customer
        counts["vehicles"] = dict(db.query(Vehicle.customer_id, func.count(Vehicle.id))
                                  .filter(Vehicle.customer_id.in_(ids)).group_by(Vehicle.customer_id).all())
        counts["jobs"] = dict(db.query(RepairOrder.customer_id, func.count(RepairOrder.id))
                              .filter(RepairOrder.customer_id.in_(ids)).group_by(RepairOrder.customer_id).all())
    from urllib.parse import urlencode
    next_page = urlencode({"search": search, "type_filter": type_filter, "page": page + 1}) if more else None
    return templates.TemplateResponse("customers/list.html", {
        "request": request, "user": user, "customers": customers, "counts": counts,
        "search": search, "type_filter": type_filter, "page": page, "next_page": next_page,
        "names": name_finder.progress(db) if user.role == "owner" else None,
    })


def _could_match(search: str):
    """SQL that keeps every customer matches() could accept (and maybe a few more, which matches() drops)."""
    from sqlalchemy import and_, or_, true
    from app import phone_lookup
    digits = "".join(ch for ch in search if ch.isdigit())
    if len(digits) >= 4:
        return phone_lookup.phone_holds(digits[-10:])
    fields = (Customer.first_name, Customer.last_name, Customer.fleet_name, Customer.email)
    # A word with letters outside plain ASCII is left to matches(): databases fold their case differently.
    return and_(true(), *(or_(*(field.ilike(f"%{_like_escape(word)}%", escape="\\") for field in fields))
                          for word in search.lower().split() if word.isascii()))


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def matches(customer: Customer, search: str) -> bool:
    """Phone in any format (602-555-0100, 6025550100, +1 602…), or every word of a name."""
    digits = "".join(ch for ch in search if ch.isdigit())
    if len(digits) >= 4:
        phone = "".join(ch for ch in (customer.phone or "") if ch.isdigit())
        return digits[-10:] in phone[-10:] or phone[-10:].endswith(digits[-10:])
    text = " ".join(filter(None, (customer.first_name, customer.last_name, customer.fleet_name, customer.email))).lower()
    return all(word in text for word in search.lower().split())


@router.get("/import", response_class=HTMLResponse)
def import_preview(request: Request, db: Session = Depends(get_db)):
    """Owner-only: everyone in Quo who isn't a customer yet. Nothing is saved here."""
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role != "owner":
        raise HTTPException(status_code=403)
    directory, problem = quo_import.fetch_directory()
    rows = quo_import.preview(db, directory) if directory else []
    return templates.TemplateResponse("customers/import.html", {
        "request": request, "user": user, "rows": rows, "problem": problem, "pretty": quo_import.pretty,
        "complete": (directory or {}).get("complete", True), "done": request.query_params.get("done"),
        "total": db.query(Customer).count(), "unnamed": name_finder.progress(db)["unnamed"],
    })


@router.post("/import")
async def import_run(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role != "owner":
        raise HTTPException(status_code=403)
    form = await request.form()
    chosen = {p for p in form.getlist("phone") if p.isdigit() and len(p) == 10}
    directory, problem = quo_import.fetch_directory()
    if problem:
        return RedirectResponse("/customers/import", status_code=303)
    made = quo_import.import_rows(db, quo_import.preview(db, directory), chosen, user.username)
    return RedirectResponse(f"/customers/import?done={made}", status_code=303)


@router.get("/new", response_class=HTMLResponse)
def new_customer_form(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    return templates.TemplateResponse("customers/form.html", {"request": request, "user": user, "customer": None})


@router.post("/new")
def create_customer(
    request: Request,
    db: Session = Depends(get_db),
    customer_type: str = Form("individual"),
    fleet_name: str = Form(""),
    first_name: str = Form(...),
    last_name: str = Form(...),
    email: str = Form(""),
    phone: str = Form(""),
    address: str = Form(""),
    notes: str = Form(""),
    vin: str = Form(""),
    year: str = Form(""),
    make: str = Form(""),
    model: str = Form(""),
    concern: str = Form(""),
    then: str = Form("customer"),
):
    """One form: the customer, optionally their vehicle, optionally the job. A known phone opens the existing file."""
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)

    digits = "".join(ch for ch in phone if ch.isdigit())[-10:]
    if len(digits) == 10:
        from app import phone_lookup
        for existing in phone_lookup.candidates(db, digits):
            if "".join(ch for ch in existing.phone if ch.isdigit())[-10:] == digits:
                return RedirectResponse(f"/customers/{existing.id}?existing=1", status_code=303)

    customer = Customer(
        customer_type=customer_type,
        fleet_name=fleet_name or None,
        first_name=first_name.strip(),
        last_name=last_name.strip(),
        email=email or None,
        phone=phone or None,
        address=address or None,
        notes=notes or None,
        name_source="staff",
    )
    db.add(customer)
    db.flush()
    vehicle = None
    if vin.strip() or make.strip() or model.strip():
        vehicle = Vehicle(customer_id=customer.id, year=int(year) if year.strip().isdigit() else None,
                          make=make.strip() or None, model=model.strip() or None,
                          vin=vin.strip().upper()[:17] or None)
        db.add(vehicle)
        db.flush()
    ro = None
    if then == "job" and vehicle is not None:
        ro = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, concern=concern.strip() or None,
                         public_token=secrets.token_urlsafe(32))
        db.add(ro)
    db.commit()
    if ro is not None:
        return RedirectResponse(f"/ro/{ro.id}", status_code=303)
    if then == "job":
        return RedirectResponse(f"/ro/new?customer_id={customer.id}", status_code=303)
    return RedirectResponse(f"/customers/{customer.id}", status_code=303)


@router.get("/{customer_id}", response_class=HTMLResponse)
def view_customer(request: Request, customer_id: int, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    customer = db.query(Customer).filter(Customer.id == customer_id).first()
    if not customer:
        raise HTTPException(status_code=404)
    staff_guide.mark_done(db, user, "lookup")
    file = customer_file.build(db, customer)
    show = request.query_params.get("show", "all")
    if show not in file["counts"]:
        show = "all"
    from app import task_board
    from app.routes.imperial_tasks import enabled as tasks_enabled
    from app.sending_pause import is_paused
    tasks = []
    if user.role == "owner" and tasks_enabled():
        try:
            tasks = task_board.open_for_customer(db, file["conversation_ids"], customer.phone)
        except Exception:
            db.rollback()
    return templates.TemplateResponse("customers/detail.html", {
        "request": request, "user": user, "customer": customer, "file": file, "show": show, "tz": PHOENIX,
        "tasks": tasks, "can_text": user.role in ("owner", "admin", "office"), "sending_paused": _paused(db, is_paused),
        "referral": _paused(db, lambda d: referrals.summary(d, customer)) if referrals.enabled() else None,
        "referral_error": request.query_params.get("referral_error"),
        "next_visit": _paused(db, lambda d: next_visit.open_offer(d, customer.id, datetime.now(timezone.utc))) if next_visit.enabled() else None,
        "review_done": _paused(db, lambda d: review_requests.asked_before(d, customer.id)),
        "recommended": recommended_service.by_vehicle(db, customer.id),
        "tag_list": tags.names_for(db, "customer", [customer.id]).get(customer.id, []), "tag_known": tags.known(db),
    })


def _office(request: Request, db: Session, customer_id: int):
    user = require_user(request, db)
    if not user:
        return None, None
    if user.role not in ("owner", "admin", "office"):
        raise HTTPException(403, "Only the office can change referrals.")
    if not referrals.enabled():
        raise HTTPException(404)
    customer = db.get(Customer, customer_id)
    if not customer:
        raise HTTPException(status_code=404)
    return user, customer


@router.post("/{customer_id}/referral-code")
def make_referral_code(request: Request, customer_id: int, db: Session = Depends(get_db)):
    """Makes the customer's sharing code. Nothing is sent to them."""
    user, customer = _office(request, db, customer_id)
    if not user:
        return RedirectResponse("/login", status_code=302)
    referrals.code_for(db, customer, user.username)
    db.commit()
    return RedirectResponse(f"/customers/{customer_id}#referrals", status_code=303)


@router.post("/{customer_id}/referred-by")
def record_referral(request: Request, customer_id: int, db: Session = Depends(get_db), code: str = Form("")):
    """A new customer gave someone's code: their first job over $200 gets $25 off."""
    user, customer = _office(request, db, customer_id)
    if not user:
        return RedirectResponse("/login", status_code=302)
    _, problem = referrals.record(db, customer, code, user.username)
    if problem:
        db.rollback()
        from urllib.parse import quote
        return RedirectResponse(f"/customers/{customer_id}?referral_error={quote(problem)}#referrals", status_code=303)
    db.commit()
    return RedirectResponse(f"/customers/{customer_id}#referrals", status_code=303)


@router.post("/{customer_id}/reviewed")
def mark_reviewed(request: Request, customer_id: int, db: Session = Depends(get_db)):
    """Already left a Google review, or shouldn't be asked: the review text never goes to them."""
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role not in ("owner", "admin", "office"):
        raise HTTPException(403, "Only the office can change this.")
    if not db.query(Customer.id).filter(Customer.id == customer_id).first():
        raise HTTPException(status_code=404)
    review_requests.mark_reviewed(db, customer_id, user.username)
    db.commit()
    return RedirectResponse(f"/customers/{customer_id}", status_code=303)


@router.post("/{customer_id}/recommendations/{line_id}/remove")
def remove_recommendation(request: Request, customer_id: int, line_id: int, db: Session = Depends(get_db)):
    """Takes a next recommended service off the customer's list. The job and its lines don't change."""
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.role not in ("owner", "admin", "office"):
        raise HTTPException(403, "Only the office can change this.")
    line = db.get(LineItem, line_id)
    if line is None or line.repair_order is None or line.repair_order.customer_id != customer_id:
        raise HTTPException(status_code=404)
    recommended_service.dismiss(db, line, user.username)
    db.commit()
    return RedirectResponse(f"/customers/{customer_id}#recommended", status_code=303)


@router.get("/{customer_id}/edit", response_class=HTMLResponse)
def edit_customer_form(request: Request, customer_id: int, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    customer = db.query(Customer).filter(Customer.id == customer_id).first()
    if not customer:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse("customers/form.html", {"request": request, "user": user, "customer": customer})


@router.post("/{customer_id}/edit")
def update_customer(
    request: Request,
    customer_id: int,
    db: Session = Depends(get_db),
    customer_type: str = Form("individual"),
    fleet_name: str = Form(""),
    first_name: str = Form(...),
    last_name: str = Form(...),
    email: str = Form(""),
    phone: str = Form(""),
    address: str = Form(""),
    notes: str = Form(""),
):
    user = require_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=302)
    customer = db.query(Customer).filter(Customer.id == customer_id).first()
    if not customer:
        raise HTTPException(status_code=404)

    customer.customer_type = customer_type
    customer.fleet_name = fleet_name or None
    if (first_name, last_name) != (customer.first_name, customer.last_name):
        customer.name_source = "staff"  # a name typed here is never replaced from Quo
    customer.first_name = first_name
    customer.last_name = last_name
    customer.email = email or None
    customer.phone = phone or None
    customer.address = address or None
    customer.notes = notes or None
    db.commit()
    return RedirectResponse(f"/customers/{customer_id}", status_code=302)


def _paused(db, check):
    try:
        return check(db)
    except Exception:
        db.rollback()
        return False
