"""Techs who get a job by text: a cell number on a tech, and a private one-job link texted from the shop line.

An outside tech (like a mobile partner) or a tech who doesn't need a dashboard login is a "links only" tech:
a normal tech row in users, so they show in the job's Tech dropdown, but with no password anyone knows and
the login page refuses them. The owner adds one in Settings > Team with a name, a cell and a company.

On a job, "Text job link to <tech>" makes a private link for that tech and that job, and queues one text from
the shop line. The messaging service sends it on its next tick, once, never retried. The text carries no
prices and no customer phone. The link opens one page: the vehicle, the job-site address, the customer's
first name, the concern, the trip buttons (Left shop, On site, Work done), a note box and a photo upload.

A link works only while the job is open, the tech is still the job's tech and turned on, and the link hasn't
been replaced by a newer one. Only a hash of the link is kept; the text's wording (with the link) is kept
until the messaging service picks it up, then cleared.

Off until migrations/20261205_tech_links.sql is applied: without the tables, nothing here shows or runs.
"""
import hashlib
import hmac
import re
import secrets
import time
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text, inspect
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import Base

TABLES = ("tech_contacts", "tech_job_links")
KIND = "tech_link"
CATEGORY = "tech_link"
SHOP_NAME = "Imperial Auto Care"


class TechContact(Base):
    """A tech's cell, company and whether they're links only. One row per tech login (users.id)."""
    __tablename__ = "tech_contacts"
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    phone = Column(String(16))
    company = Column(String(80))
    links_only = Column(Boolean, nullable=False, default=False)
    updated_by = Column(String(64))
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class TechJobLink(Base):
    """One private link for one tech on one job. Only a hash of the link is stored."""
    __tablename__ = "tech_job_links"
    id = Column(Integer, primary_key=True)
    repair_order_id = Column(Integer, ForeignKey("repair_orders.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash = Column(String(64), unique=True, nullable=False)
    pending_text = Column(Text)  # the text, link included, until the messaging service picks it up
    created_by = Column(String(64))
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    last_opened_at = Column(DateTime(timezone=True))
    revoked_at = Column(DateTime(timezone=True))


# ---------------------------------------------------------------- switched on?

_ready: dict = {}


def ready(db: Session) -> bool:
    """True once both tables exist. A missing table is checked again a minute later."""
    bind = db.get_bind()
    at, ok = _ready.get(id(bind), (0.0, False))
    if ok or (at and time.monotonic() - at < 60):
        return ok
    try:
        checker = inspect(bind)
        ok = all(checker.has_table(t) for t in TABLES)
    except SQLAlchemyError:
        ok = False
    _ready[id(bind)] = (time.monotonic(), ok)
    return ok


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value):
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


# ---------------------------------------------------------------- techs

def mobile(phone) -> str | None:
    from app import approval_links
    return approval_links.mobile(phone)


def pretty(phone: str | None) -> str:
    digits = "".join(c for c in (phone or "") if c.isdigit())[-10:]
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}" if len(digits) == 10 else (phone or "")


def contacts(db: Session) -> dict:
    """{user_id: TechContact}, or {} before the tables exist."""
    if not ready(db):
        return {}
    try:
        return {c.user_id: c for c in db.query(TechContact).all()}
    except SQLAlchemyError:
        db.rollback()
        return {}


def contact_for(db: Session, user_id: int | None) -> TechContact | None:
    if user_id is None or not ready(db):
        return None
    try:
        return db.get(TechContact, user_id)
    except SQLAlchemyError:
        db.rollback()
        return None


def links_only(db: Session, user) -> bool:
    """True for a tech who gets jobs by text and has no dashboard login."""
    contact = contact_for(db, getattr(user, "id", None))
    return bool(contact and contact.links_only)


def name_of(user) -> str:
    return (user.full_name or user.username or "Tech").strip() if user else "Tech"


def first_name(user) -> str:
    return name_of(user).split()[0]


def label(user, contact: TechContact | None = None) -> str:
    """How a tech reads in the Tech dropdown: "Alex · Legacy Mobile Solutions"."""
    name = name_of(user)
    return f"{name} · {contact.company}" if contact and contact.company else name


def _username(db: Session, name: str) -> str:
    from app.models import User
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "tech"
    from app.tenancy import all_shops
    for _ in range(20):
        candidate = f"tech-{base}-{secrets.token_hex(2)}"
        with all_shops():  # user names are unique across every shop
            taken = db.query(User).filter(User.username == candidate).first()
        if not taken:
            return candidate
    raise ValueError("Couldn't make a username. Try again.")


def _lock_login(db: Session, user) -> None:
    """No one knows the new password, every open session ends, and two-step sign-in is cleared."""
    from app.auth import hash_password
    from app.security import UserMfa
    user.password_hash = hash_password(secrets.token_urlsafe(32))
    user.must_change_password = False
    mfa = db.get(UserMfa, user.id)
    if mfa is not None:
        db.delete(mfa)


def _clean(name: str, phone: str, company: str) -> tuple[str, str | None, str | None]:
    name = " ".join((name or "").split())[:128]
    if not name:
        raise ValueError("Type the tech's name.")
    cell = None
    if (phone or "").strip():
        cell = mobile(phone)
        if cell is None:
            raise ValueError("That cell number doesn't look right. Use 10 digits.")
    from app.config import OWNER_PHONE
    if cell and cell == mobile(OWNER_PHONE):
        raise ValueError("That's the owner's number. Use the tech's own cell.")
    return name, cell, (" ".join((company or "").split())[:80] or None)


def add_tech(db: Session, name: str, phone: str, company: str, who: str):
    """A links-only tech: shows in the Tech dropdown and gets job links by text, but can't sign in."""
    from app.models import User
    name, cell, company = _clean(name, phone, company)
    if cell is None:
        raise ValueError("Type the tech's cell, so job links can be texted to them.")
    taken = db.query(TechContact).filter(TechContact.phone == cell).first()
    if taken is not None:
        raise ValueError("That cell is already on another tech.")
    user = User(username=_username(db, name), full_name=name, role="tech", is_active=True,
                password_hash="!", must_change_password=False)
    db.add(user)
    db.flush()
    _lock_login(db, user)
    db.add(TechContact(user_id=user.id, phone=cell, company=company, links_only=True, updated_by=who[:64]))
    db.flush()
    return user


def edit(db: Session, target, name: str, phone: str, company: str, make_links_only: bool | None, who: str) -> str:
    """Saves a team member's name (and, for techs, their cell, company and links-only switch).
    Returns what changed in a few words."""
    name, cell, company = _clean(name, phone, company)
    target.full_name = name
    if target.role != "tech":
        return "name"  # the owner, admins and the office keep their logins; only the name changes
    contact = db.get(TechContact, target.id)
    if cell:
        taken = db.query(TechContact).filter(TechContact.phone == cell, TechContact.user_id != target.id).first()
        if taken is not None:
            raise ValueError("That cell is already on another tech.")
    if contact is None:
        contact = TechContact(user_id=target.id, links_only=False)
        db.add(contact)
    turning_off_login = bool(make_links_only) and not contact.links_only
    if make_links_only and not cell:
        raise ValueError("A links-only tech needs a cell, so job links can reach them.")
    contact.phone, contact.company = cell, company
    if make_links_only is not None:
        contact.links_only = bool(make_links_only)
    contact.updated_by, contact.updated_at = who[:64], _now()
    if turning_off_login:
        _lock_login(db, target)
        return "links_only"
    return "saved"


def login_refused(db: Session, user) -> bool:
    """The login page refuses links-only techs whatever password is typed."""
    try:
        return links_only(db, user)
    except Exception:
        return False


def give_back_login(db: Session, target) -> None:
    """A password reset turns a links-only tech back into a login."""
    contact = contact_for(db, target.id)
    if contact is not None and contact.links_only:
        contact.links_only = False
        contact.updated_at = _now()


# ---------------------------------------------------------------- links

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def url_for(token: str) -> str:
    from app import public_links
    return public_links.public_url(f"/t/{token}")


def _vehicle(ro) -> str:
    v = ro.vehicle
    if v is None:
        return "the vehicle"
    return " ".join(str(x) for x in (v.year, v.make, v.model) if x) or "the vehicle"


_PHONE = re.compile(r"\+?\d[\d\s().-]{8,}\d")
_MONEY = re.compile(r"\$\s?\d|\d\s?(?:dollars|bucks)\b|\b(?:quote|quoted|price|paid|owes?|deposit|total)\b", re.I)
_EMAIL = re.compile(r"\S+@\S+")
_BOOKING = re.compile(r"^Online booking:\s*", re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+")


def concern(ro, limit: int = 160) -> str:
    """The customer's concern for a tech: any sentence with a phone number, an email or money in it is left out."""
    lines = [ln.strip() for ln in (ro.concern or "").splitlines() if ln.strip()]
    lines = [ln for ln in lines if not ln.lower().startswith(("launch offer", "reference", "contact:", "phone", "email"))]
    sentences = [bit for ln in lines for bit in _SENTENCE.split(_BOOKING.sub("", ln)) if bit.strip()]
    kept = [bit for bit in sentences if not (_PHONE.search(bit) or _MONEY.search(bit) or _EMAIL.search(bit))]
    kept = [bit.strip() if bit.strip()[-1:] in ".!?" else bit.strip() + "." for bit in kept]
    text = " ".join(" ".join(kept).split()).strip(" .,;-")
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(" .,;-") + "..."
    return text


def is_mobile(db: Session, ro) -> bool:
    from app.appointment_model import Appointment
    try:
        return db.query(Appointment.id).filter(Appointment.repair_order_id == ro.id, Appointment.location == "mobile",
                                               Appointment.status != "cancelled").first() is not None
    except SQLAlchemyError:
        db.rollback()
        return False


def street(ro) -> str:
    """Just the street name ("El Mirage Rd"), never the house number, for the text."""
    address = ((ro.customer.address if ro.customer else "") or "").split(",")[0].strip()
    return re.sub(r"^\d+[A-Za-z]?\s+", "", address)


def message_for(db: Session, ro, tech, url: str) -> str:
    where = "at the shop"
    if is_mobile(db, ro):
        road = street(ro)
        where = f"mobile on {road}" if road else "mobile"
    said = concern(ro, 120)
    text = f"Hi {first_name(tech)}, it's Jae at {SHOP_NAME}. Job #{ro.id}: {_vehicle(ro)}, {where}."
    if said:
        text += f" {said[0].upper()}{said[1:]}."
    return text + f" Job details and address: {url} Reply here with what you find. Jae"


def why_not(db: Session, ro, tech) -> str | None:
    """Why a job link can't be texted to this tech right now, or None when it can."""
    from app.config import OWNER_PHONE
    from app.ro_status_policy import CLOSED_STATUSES
    from app import tenancy
    if not ready(db):
        return "Texting job links to techs isn't switched on yet."
    if tenancy.enabled() and (getattr(ro, "shop_id", None) or tenancy.DEFAULT_SHOP_ID) != tenancy.DEFAULT_SHOP_ID:
        # Job links go out from Imperial's shop line, signed Jae: never for another shop's job.
        return "Your shop doesn't have its own text line yet, so job links can't be texted from here."
    if tech is None or tech.role != "tech" or tech.is_active is False:
        return "Pick a tech who's turned on."
    if ro.assigned_tech_id != tech.id:
        return f"Set {first_name(tech)} as this job's tech first."
    if ro.status in CLOSED_STATUSES:
        return "This job is closed."
    contact = contact_for(db, tech.id)
    cell = mobile(contact.phone) if contact else None
    if cell is None:
        return f"Add {first_name(tech)}'s cell in Settings > Team first."
    if cell == mobile(OWNER_PHONE):
        return "That's the owner's number."
    return None


def queue_text(db: Session, ro, tech, who: str) -> tuple[TechJobLink, str]:
    """Makes a fresh link for this tech and job (older ones stop working) and queues one text from the shop
    line. Returns the link row and its address. The caller commits."""
    from app.dispatch_model import DispatchAudit, DispatchOutbound
    problem = why_not(db, ro, tech)
    if problem:
        raise ValueError(problem)
    now = _now()
    for old in db.query(TechJobLink).filter(TechJobLink.repair_order_id == ro.id, TechJobLink.revoked_at.is_(None)).all():
        old.revoked_at, old.pending_text = now, None
    token = secrets.token_urlsafe(24)
    link = TechJobLink(repair_order_id=ro.id, user_id=tech.id, token_hash=_hash(token), created_by=who[:64])
    db.add(link)
    db.flush()
    url = url_for(token)
    link.pending_text = message_for(db, ro, tech, url)
    db.add(DispatchOutbound(dedupe_key=f"techlink:{link.id}", kind=KIND, status="queued"))
    db.add(DispatchAudit(item_id=None, actor=who[:64], action="tech_link_queued", detail=f"job {ro.id} tech {tech.id}"))
    return link, url


def latest(db: Session, ro) -> dict | None:
    """The job page's note on the newest link: who, when, and whether the text went."""
    from app.dispatch_model import DispatchOutbound
    from app.models import User
    if not ready(db):
        return None
    try:
        link = (db.query(TechJobLink).filter(TechJobLink.repair_order_id == ro.id)
                .order_by(TechJobLink.id.desc()).first())
        if link is None:
            return None
        row = db.query(DispatchOutbound).filter(DispatchOutbound.dedupe_key == f"techlink:{link.id}").first()
        tech = db.get(User, link.user_id)
    except SQLAlchemyError:
        db.rollback()
        return None
    state = {"queued": "waiting to send", "reserved": "sending", "sent": "sent",
             "failed": "didn't send", "skipped": "not sent"}.get(row.status if row else "", "")
    from app import uhaul
    return {"tech": first_name(tech), "state": state, "live": link.revoked_at is None and ro.assigned_tech_id == link.user_id,
            "at": uhaul._local(_aware(link.created_at), "%a %I:%M %p") if link.created_at else "",
            "opened": uhaul._local(_aware(link.last_opened_at), "%a %I:%M %p") if link.last_opened_at else ""}


def find(db: Session, token: str):
    """(link, job, tech) for a link that still works, else None."""
    from app.models import RepairOrder, User
    from app.ro_status_policy import CLOSED_STATUSES
    token = (token or "").strip()
    if len(token) < 20 or len(token) > 64 or not ready(db):
        return None
    try:
        link = db.query(TechJobLink).filter(TechJobLink.token_hash == _hash(token)).first()
    except SQLAlchemyError:
        db.rollback()
        return None
    if link is None or link.revoked_at is not None or not hmac.compare_digest(link.token_hash, _hash(token)):
        return None
    ro = db.get(RepairOrder, link.repair_order_id)
    tech = db.get(User, link.user_id)
    if (ro is None or tech is None or tech.is_active is False or ro.status in CLOSED_STATUSES
            or ro.assigned_tech_id != tech.id):
        return None
    return link, ro, tech


def add_note(ro, tech, note: str, now: datetime | None = None) -> str:
    """Adds the tech's note to the job's tech notes, signed and timed."""
    from app import uhaul
    note = " ".join((note or "").split())[:1000]
    if not note:
        raise ValueError("Type what you found first.")
    stamp = uhaul._local(now or _now(), "%b %d %I:%M %p")
    line = f"[{stamp} {name_of(tech)}] {note}"
    ro.tech_notes = (ro.tech_notes.rstrip() + "\n" if (ro.tech_notes or "").strip() else "") + line
    return line


def notes_from(ro, tech) -> list[str]:
    """The notes this tech left on this job, oldest first, for their page."""
    mark = f" {name_of(tech)}] "
    return [ln for ln in (ro.tech_notes or "").splitlines() if ln.startswith("[") and mark in ln]


# ---------------------------------------------------------------- the messaging service's tick

def _skip(db: Session, row, now: datetime, why: str) -> None:
    from app.dispatch_model import DispatchAudit
    row.status, row.updated_at = "skipped", now
    db.add(DispatchAudit(item_id=None, actor="system", action="tech_link_skipped", detail=why[:255]))


def due(db: Session, now: datetime | None = None) -> list[dict]:
    """Hands each waiting job-link text to the messaging service once, as {key, phone, text}."""
    from app.dispatch_model import DispatchOutbound
    if not ready(db):
        return []
    now = now or _now()
    rows = (db.query(DispatchOutbound).filter_by(kind=KIND, status="queued")
            .order_by(DispatchOutbound.id).with_for_update(skip_locked=True).limit(10).all())
    out = []
    for row in rows:
        link_id = row.dedupe_key.split(":", 1)[-1]
        link = db.get(TechJobLink, int(link_id)) if link_id.isdigit() else None
        found = None
        if link is not None and link.revoked_at is None and link.pending_text:
            from app.models import RepairOrder, User
            ro, tech = db.get(RepairOrder, link.repair_order_id), db.get(User, link.user_id)
            found = (ro, tech) if ro is not None and tech is not None else None
        if found is None:
            _skip(db, row, now, "link replaced or gone")
            continue
        ro, tech = found
        problem = why_not(db, ro, tech)
        if problem:
            link.pending_text = None
            _skip(db, row, now, problem)
            continue
        contact = contact_for(db, tech.id)
        row.status, row.updated_at = "reserved", now
        out.append({"key": row.dedupe_key, "phone": mobile(contact.phone), "text": link.pending_text})
        link.pending_text = None  # the wording with the link leaves the database once it's handed over
    db.commit()
    return out


def tech_for_phone(db: Session, phone: str | None):
    """The tech whose cell this is, or None. Used to keep a tech's replies out of customer auto-replies."""
    cell = mobile(phone)
    if cell is None or not ready(db):
        return None
    try:
        contact = db.query(TechContact).filter(TechContact.phone == cell).first()
        if contact is None:
            return None
        from app.models import User
        return db.get(User, contact.user_id)
    except SQLAlchemyError:
        db.rollback()
        return None
