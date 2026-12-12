"""Julie's guided tips: five short lessons that walk an office login through the real dashboard screens.

On for office (Office Coordinator) logins only. The owner, admins and techs never see it. A lesson ticks off
only when she does the real thing (sends a reply, opens a customer's file, asks a customer to approve, saves a
visit, opens Invoices), never by tapping Next. Progress is saved to her login, so her phone and the shop
computer match. She can turn the tips off once she's comfortable; the owner can turn them back on from
Settings, Team.

Off until migrations/20261206_staff_guide.sql is applied: without the table, nothing here shows or runs.
"""
import json
import time
from datetime import datetime, timezone

from markupsafe import Markup
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text, inspect
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import Base

TABLE = "staff_guide"
ROLES = ("office",)

ANY = ".*"
CUSTOMER = r"^/customers/\d+/?$"
JOB = r"^/ro/\d+/?$"

# key, title, where it starts, what finishes it, and the steps. Each step: the page it belongs to (a regex on
# the path), what to ring (CSS selectors, first one showing wins; empty: no ring) and the words.
LESSONS = [
    {
        "key": "reply", "title": "Answer a customer message", "done_when": "you send your first reply",
        "start": "Open Messages to start.", "start_href": "/messages",
        "steps": [
            {"path": ANY, "sel": ".ml-row, .bottom-nav a[href='/messages'], .sidebar a.nav-item[href='/messages']",
             "text": "Open Messages. Anyone waiting on a reply is at the top."},
            {"path": r"^/(messages|customers/\d+)", "sel": ".ml-row, section[aria-label='Right now']",
             "text": "Open the conversation and read the whole thread and any call notes first."},
            {"path": r"^/(customers/\d+|dashboard)", "sel": "#reply-text, [data-reply-box]",
             "text": "Read every word of any draft in the reply box, fix it, then press Send. It texts them from the shop line."},
            {"path": r"^/(customers/\d+|dashboard)", "sel": "#reply-text, [data-reply-box]",
             "text": "Not on the price list, or needs Jae? Say you'll check, then leave Jae a note."},
        ],
    },
    {
        "key": "lookup", "title": "Look up a customer", "done_when": "you open a customer's file",
        "start": "Open Customers to start.", "start_href": "/customers/",
        "steps": [
            {"path": r"^/customers/?$", "sel": "input[name='search']",
             "text": "Search Customers by name or phone."},
            {"path": CUSTOMER, "sel": "section[aria-label='Right now']",
             "text": "Open the file: Right now, Vehicles and Repair Orders."},
            {"path": CUSTOMER, "sel": "#file",
             "text": "The customer file shows Billed, Paid and Owes."},
            {"path": CUSTOMER, "sel": "h1",
             "text": "Name shows Unknown? Ask Jae how to fix it."},
        ],
    },
    {
        "key": "quote", "title": "Send a quote for approval", "done_when": "you text a customer their approval link",
        "start": "Open a job from Repair Orders to start.", "start_href": "/ro/",
        "steps": [
            {"path": JOB, "sel": "#line-items",
             "text": "Check each job holds its parts and labor, and the total is right."},
            {"path": JOB, "sel": "form[action$='/text-link-now'] button, form[action$='/request-approval'] button",
             "text": "Simple parts-and-labor job: press Text them their approval link now. It goes out right away from the shop line."},
            {"path": JOB, "sel": "form[action$='/text-link-now'] button, form[action$='/request-approval'] button",
             "text": "Lots of moving pieces: leave Jae a note first, send after his yes."},
            {"path": JOB, "sel": "",
             "text": "Once it goes out, open the link as the customer sees it: items, prices, total, no (null)."},
        ],
    },
    {
        "key": "book", "title": "Book a visit", "done_when": "a visit is saved",
        "start": "Open a job from Repair Orders to start.", "start_href": "/ro/",
        "steps": [
            {"path": JOB, "sel": "a[href^='/appointments/calendar?ro=']",
             "text": "Open the job and press Schedule."},
            {"path": r"^/appointments/calendar", "sel": "#picker",
             "text": "No Monday mornings. Leave an hour after each shop visit."},
            {"path": r"^/appointments/calendar", "sel": "#appointment-form button[type='submit']",
             "text": "Press Save this time, then check it on the Calendar."},
            {"path": r"^/appointments", "sel": "",
             "text": "Customer wants to book themselves? Point them to imperialautophx.com."},
        ],
    },
    {
        "key": "payment", "title": "Check a payment", "done_when": "you open Invoices",
        "start": "Open a job from Repair Orders to start.", "start_href": "/ro/",
        "steps": [
            {"path": JOB, "sel": "#deposits",
             "text": "On the job, read the Deposit line: paid, short or none."},
            {"path": r"^/invoices/?$", "sel": "#unpaid",
             "text": "On Invoices, see if the job is under Unpaid or Paid."},
            {"path": r"^/invoices/?$", "sel": "#paid",
             "text": "Then Zelle, Apple Pay and QuickBooks. If any one shows it, it's paid: say nothing to the customer and tell Jae."},
            {"path": r"^/invoices/?$", "sel": "",
             "text": "Can't see one of them? Ask Jae before reminding anyone."},
        ],
    },
]
KEYS = tuple(lesson["key"] for lesson in LESSONS)
# Buttons that get a small "Ask Jae first" note while tips are on.
WARN = ["form[action='/dispatch/sending'] button", "form[action$='/delete'] button"]


class StaffGuide(Base):
    """One row per office login: tips on or off, and which lessons are done."""
    __tablename__ = TABLE
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tips_on = Column(Boolean, nullable=False, default=True)
    done = Column(Text, nullable=False, default="")  # comma list of lesson keys
    updated_by = Column(String(64))
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


# ---------------------------------------------------------------- switched on?

_ready: dict = {}


def ready(db: Session) -> bool:
    """True once the table exists. A missing table is checked again a minute later."""
    bind = db.get_bind()
    at, ok = _ready.get(id(bind), (0.0, False))
    if ok or (at and time.monotonic() - at < 60):
        return ok
    try:
        ok = inspect(bind).has_table(TABLE)
    except SQLAlchemyError:
        ok = False
    _ready[id(bind)] = (time.monotonic(), ok)
    return ok


def for_role(user) -> bool:
    return getattr(user, "role", None) in ROLES and getattr(user, "id", None) is not None


# ---------------------------------------------------------------- state

def _row(db: Session, user_id: int, create: bool = False):
    row = db.get(StaffGuide, user_id)
    if row is None and create:
        row = StaffGuide(user_id=user_id, tips_on=True, done="")
        db.add(row)
    return row


def _done(row) -> list[str]:
    return [k for k in (row.done or "").split(",") if k in KEYS] if row else []


def state(db: Session, user) -> dict | None:
    """What the page needs, or None when the guide doesn't apply (not office, or table missing)."""
    if not for_role(user) or not ready(db):
        return None
    try:
        row = _row(db, user.id)
    except SQLAlchemyError:
        return None
    done = _done(row)
    return {"on": True if row is None else bool(row.tips_on), "done": done,
            "count": len(done), "total": len(KEYS)}


def mark_done(db: Session, user, key: str) -> bool:
    """Tick a lesson off after the real action. Commits on its own; never breaks the action itself."""
    if key not in KEYS or not for_role(user):
        return False
    try:
        if not ready(db):
            return False
        row = _row(db, user.id, create=True)
        done = _done(row)
        if key in done:
            return False
        row.done = ",".join(done + [key])
        row.updated_by = user.username
        row.updated_at = datetime.now(timezone.utc)
        db.commit()
        return True
    except SQLAlchemyError:
        db.rollback()
        return False


def set_on(db: Session, user_id: int, on: bool, by: str) -> bool:
    if not ready(db):
        return False
    row = _row(db, user_id, create=True)
    row.tips_on = bool(on)
    row.updated_by = by
    row.updated_at = datetime.now(timezone.utc)
    db.commit()
    return True


def team_view(db: Session) -> dict:
    """{user_id: {"on": bool, "count": n}} for the Settings Team list. Empty until the table exists."""
    if not ready(db):
        return {}
    try:
        return {r.user_id: {"on": bool(r.tips_on), "count": len(_done(r))} for r in db.query(StaffGuide).all()}
    except SQLAlchemyError:
        return {}


# ---------------------------------------------------------------- template global

def page_state(user):
    """Used by base.html. Opens its own short session, like the bell count."""
    if not for_role(user):
        return None
    try:
        from app.database import SessionLocal
        with SessionLocal() as db:
            return state(db, user)
    except Exception:
        return None


def lessons_json() -> Markup:
    data = {"lessons": LESSONS, "warn": WARN}
    text = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return Markup(text)
