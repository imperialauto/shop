"""Messages: every customer text conversation from the shop line on one page.

One row per customer, newest first, with the last text, the open job and whether the
customer is waiting on a reply. Opening a row goes to the customer's file, which holds
the whole thread and the reply box (the same safe send path as the rest of the app).
Texts from numbers that aren't a customer yet show from the reply queue. Read only.
"""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.appointments import PHOENIX
from app.auth import get_current_user
from app.database import get_db
from app.dispatch_model import OPEN_STATUSES, DispatchItem
from app.models import Communication, Customer, RepairOrder
from app.ro_status_policy import CLOSED_STATUSES
from app.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")

FILTERS = (("needs", "Needs a reply"), ("all", "All"), ("job", "Has a job"), ("nojob", "No job yet"))
LIMIT = 200
# Reply-queue items the app makes itself (website, email, reminders, payment links) aren't a
# customer waiting on a text, so they don't mark a conversation "Needs a reply".
MADE_BY_APP = ("WEB", "PICKUP", "DIAG", "LATER", "OIL", "LINK", "DEP", "BALANCE", "QUOTE", "REV")


def _digits(phone) -> str:
    return "".join(c for c in str(phone or "") if c.isdigit())[-10:]


def _when(value):
    if value is None:
        return None
    value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return value.astimezone(PHOENIX)


def _ago(value, now) -> str:
    if value is None:
        return ""
    secs = max((now - value).total_seconds(), 0)
    if secs < 60:
        return "now"
    if secs < 3600:
        return f"{int(secs // 60)}m"
    if value.date() == now.date():
        return value.strftime("%-I:%M %p")
    if (now.date() - value.date()).days < 7:
        return value.strftime("%a")
    return value.strftime("%b %-d")


def _name(customer: Customer | None, fallback: str | None = None) -> str:
    if customer is not None:
        if customer.customer_type == "fleet" and customer.fleet_name:
            return customer.fleet_name
        full = " ".join(p for p in (customer.first_name, customer.last_name) if p and not p.lower().startswith("unknown"))
        if full:
            return full
        if customer.phone:
            return customer.phone
    return fallback or "Unknown number"


def conversations(db: Session) -> list[dict]:
    """Newest conversation first. Each has: name, last, inbound, at, job, needs_reply, link."""
    newest = (db.query(Communication.customer_id, func.max(Communication.id).label("last_id"))
              .filter(Communication.channel == "sms", Communication.customer_id.isnot(None))
              .group_by(Communication.customer_id).subquery())
    last_texts = (db.query(Communication).join(newest, Communication.id == newest.c.last_id)
                  .order_by(Communication.created_at.desc()).limit(LIMIT).all())
    ids = [c.customer_id for c in last_texts]
    customers = {c.id: c for c in db.query(Customer).filter(Customer.id.in_(ids or [0]))}
    jobs: dict[int, RepairOrder] = {}
    for ro in (db.query(RepairOrder).filter(RepairOrder.customer_id.in_(ids or [0]),
                                            RepairOrder.status.notin_(CLOSED_STATUSES))
               .order_by(RepairOrder.created_at.asc())):
        jobs[ro.customer_id] = ro  # the newest open job wins
    open_items = [i for i in db.query(DispatchItem).filter(DispatchItem.status.in_(OPEN_STATUSES))
                  if not (i.quo_conversation_id or "").startswith(MADE_BY_APP)]
    waiting_ids = {i.customer_id for i in open_items if i.customer_id}
    waiting_phones = {_digits(i.customer_phone) for i in open_items if i.customer_id is None}

    rows = []
    for text in last_texts:
        customer = customers.get(text.customer_id)
        job = jobs.get(text.customer_id)
        phone = _digits(customer.phone if customer else "")
        rows.append({
            "key": f"c{text.customer_id}",
            "name": _name(customer),
            "last": " ".join((text.body or "").split())[:160],
            "inbound": text.direction == "inbound",
            "at": _when(text.created_at),
            "job": job,
            "needs_reply": text.customer_id in waiting_ids or (phone and phone in waiting_phones),
            "link": f"/customers/{text.customer_id}#file",
        })
    # Someone who texted before they were a customer: only the reply queue knows them.
    known = {_digits(c.phone) for c in customers.values() if c.phone}
    for item in open_items:
        if item.customer_id or _digits(item.customer_phone) in known:
            continue
        rows.append({
            "key": f"q{item.id}",
            "name": item.contact_name or item.customer_phone or "Unknown number",
            "last": " ".join((item.summary or "").split())[:160],
            "inbound": True,
            "at": _when(item.updated_at or item.created_at),
            "job": None,
            "needs_reply": True,
            "link": "/dashboard/inbox",
        })
    rows.sort(key=lambda r: r["at"] or datetime.min.replace(tzinfo=PHOENIX), reverse=True)
    return rows


def pick(rows: list[dict], show: str, q: str) -> list[dict]:
    if show == "needs":
        rows = [r for r in rows if r["needs_reply"]]
    elif show == "job":
        rows = [r for r in rows if r["job"]]
    elif show == "nojob":
        rows = [r for r in rows if not r["job"]]
    q = q.strip().lower()
    if q:
        rows = [r for r in rows if q in r["name"].lower() or q in r["last"].lower()
                or (r["job"] and q.lstrip("#") == str(r["job"].id))]
    return rows


@router.get("/messages", response_class=HTMLResponse)
def messages(request: Request, show: str = "all", q: str = "", db: Session = Depends(get_db)):
    try:
        user = get_current_user(request, db)
    except HTTPException:
        return RedirectResponse("/login", status_code=302)
    show = show if show in dict(FILTERS) else "all"
    everyone = conversations(db)
    counts = {key: len(pick(everyone, key, "")) for key, _ in FILTERS}
    now = datetime.now(PHOENIX)
    rows = [dict(r, ago=_ago(r["at"], now)) for r in pick(everyone, show, q)]
    return templates.TemplateResponse("messages/list.html", {
        "request": request, "user": user, "rows": rows, "filters": FILTERS,
        "show": show, "q": q, "counts": counts,
    })
