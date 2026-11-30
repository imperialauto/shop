"""Port to port: when a tech leaves the shop, gets on site, finishes and gets back, for every mobile job.

This is the one place those times live for ordinary mobile jobs, and the one place the phone links live for
mobile jobs and U-Haul trips alike. U-Haul trips keep their times on the U-Haul request (its bill-out sheet
reads them there); this module stamps them through app.uhaul.step, so both kinds go through one door.

Steps, in order: left (left the shop), on_site, done (work done, leaving the site), back (back at the shop).
done is optional, and so is on_site: Back at shop can follow any step after Left shop (a call cancelled on
the way still gets its drive home). Any later screen that shows its own buttons
for a mobile job (On the way, I'm here, Done) should call mark() with left, on_site and done, so a job never
has two sets of times.

How each time gets stamped:
- A tap on the job page, by anyone working the job.
- Leaving and getting back with no tap: an iPhone Shortcuts automation (Leave and Arrive at the shop) posts to
  the phone's private link. phone_leave and phone_back stamp a job only when exactly one fits, and the answer
  says what happened.
- On site with no tap: while the job page is open on the phone with location allowed, the page stamps On site
  once the phone is within ARRIVE_METERS of the job site.

Only the times are kept, plus which of them the phone stamped. No trail of where anyone went is stored.
Everything stays editable, and Undo clears the last stamp.

Off until migrations/20261129_port_times.sql is applied and PORT_TIMES_ENABLED=true is set.
"""
import hashlib
import hmac
import os
import secrets
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, String, inspect
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, relationship

from app import uhaul, uhaul_location
from app.database import Base

STEPS = ("left", "on_site", "done", "back")
FIELD = {"left": "left_at", "on_site": "on_site_at", "done": "done_at", "back": "back_at"}
LABEL = {"left": "Left shop", "on_site": "On site", "done": "Work done", "back": "Back at shop"}
LEAVE_WITHIN = uhaul_location.LEAVE_WITHIN
BACK_WITHIN = uhaul_location.BACK_WITHIN
ACTIVE_APPOINTMENTS = ("tentative", "confirmed")
TABLES = ("job_trips", "phone_links")


class PhoneLink(Base):
    """A private link one phone's Shortcuts automations post to. Only a hash of it is stored."""
    __tablename__ = "phone_links"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    label = Column(String(64))
    token_hash = Column(String(64), unique=True, nullable=False)
    created_by = Column(String(64))
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    last_used_at = Column(DateTime(timezone=True))
    last_said = Column(String(200))
    revoked_at = Column(DateTime(timezone=True))

    user = relationship("User")


class JobTrip(Base):
    """One mobile job's trip: where the job is and the four times. One row per job."""
    __tablename__ = "job_trips"
    id = Column(Integer, primary_key=True)
    repair_order_id = Column(Integer, ForeignKey("repair_orders.id", ondelete="CASCADE"), nullable=False, unique=True)
    site_address = Column(String(600))
    site_lat = Column(Float)
    site_lng = Column(Float)
    site_checked_at = Column(DateTime(timezone=True))
    left_at = Column(DateTime(timezone=True))
    on_site_at = Column(DateTime(timezone=True))
    done_at = Column(DateTime(timezone=True))
    back_at = Column(DateTime(timezone=True))
    auto_steps = Column(String(64))  # which of the steps the phone stamped
    updated_by = Column(String(64))
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


# ---------------------------------------------------------------- switched on?

_ready: dict = {}


def enabled() -> bool:
    return os.getenv("PORT_TIMES_ENABLED", "").strip().lower() == "true"


def ready(db: Session) -> bool:
    """True once switched on and both tables exist. A missing table is checked again a minute later."""
    if not enabled():
        return False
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


# ---------------------------------------------------------------- phone links

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_link(db: Session, user, label: str, who: str) -> tuple[PhoneLink, str]:
    """Makes a link for one person's phone. The token is shown once and never stored."""
    token = secrets.token_urlsafe(24)
    link = PhoneLink(user_id=user.id, label=(label or user.full_name or user.username)[:64],
                     token_hash=_hash(token), created_by=who[:64])
    db.add(link)
    db.flush()
    return link, token


def find_link(db: Session, token: str) -> PhoneLink | None:
    token = (token or "").strip()
    if len(token) < 20:
        return None
    link = db.query(PhoneLink).filter(PhoneLink.token_hash == _hash(token)).first()
    if link is None or link.revoked_at is not None or not hmac.compare_digest(link.token_hash, _hash(token)):
        return None
    return link


def links(db: Session) -> list:
    return db.query(PhoneLink).order_by(PhoneLink.revoked_at.isnot(None), PhoneLink.id.desc()).all()


# ---------------------------------------------------------------- which jobs are mobile

def mobile_appointment(db: Session, ro_id: int):
    """The job's newest mobile appointment that isn't cancelled, or None for a shop job."""
    from app.appointment_model import Appointment
    return (db.query(Appointment)
            .filter(Appointment.repair_order_id == ro_id, Appointment.location == "mobile",
                    Appointment.status != "cancelled")
            .order_by(Appointment.starts_at.desc()).first())


def trip_for(db: Session, ro, create: bool = False) -> JobTrip | None:
    trip = db.query(JobTrip).filter(JobTrip.repair_order_id == ro.id).first()
    if trip is None and create:
        address = " ".join(((ro.customer.address if ro.customer else "") or "").split())[:600] or None
        trip = JobTrip(repair_order_id=ro.id, site_address=address)
        db.add(trip)
        db.flush()
    return trip


def by_phone(trip) -> set:
    return {s for s in ((trip.auto_steps if trip else "") or "").split(",") if s}


def _mark_phone(trip, step: str) -> None:
    trip.auto_steps = ",".join(sorted(by_phone(trip) | {step}))


def _unmark_phone(trip, step: str) -> None:
    trip.auto_steps = ",".join(sorted(by_phone(trip) - {step})) or None


# ---------------------------------------------------------------- stamping

def _aware(value):
    return uhaul._aware(value)


def _local(when, fmt="%I:%M %p") -> str:
    return uhaul._local(when, fmt).lstrip("0") if when else ""


def next_step(trip) -> str | None:
    """The step a tap stamps next. Back at shop is also offered once the trip has left."""
    if trip is None or trip.left_at is None:
        return "left"
    if trip.back_at is not None:
        return None
    if trip.on_site_at is None:
        return "on_site"
    if trip.done_at is None:
        return "done"
    return "back"


def mark(db: Session, ro, step: str, who: str, now: datetime | None = None, phone: bool = False) -> JobTrip:
    """Stamps one step on a mobile job. Steps go forward in order; Back at shop may follow any step after Left."""
    if step not in STEPS:
        raise ValueError("That isn't a trip step.")
    trip = trip_for(db, ro, create=True)
    if getattr(trip, FIELD[step]) is not None:
        raise ValueError(f"{LABEL[step]} is already marked. Undo it first to mark it again.")
    expected = next_step(trip)
    if not (step == expected or (step == "back" and expected in ("on_site", "done"))):
        need = LABEL.get(expected or "", "")
        raise ValueError(f"Mark {need} first." if need else "This trip is finished. Undo Back at shop to change it.")
    setattr(trip, FIELD[step], now or datetime.now(timezone.utc))
    (_mark_phone if phone else _unmark_phone)(trip, step)
    trip.updated_by, trip.updated_at = who[:64], datetime.now(timezone.utc)
    return trip


def undo(db: Session, ro, who: str) -> str | None:
    """Clears the last stamped step. Returns which one, or None when nothing was stamped."""
    trip = trip_for(db, ro)
    if trip is None:
        return None
    for step in reversed(STEPS):
        if getattr(trip, FIELD[step]) is not None:
            setattr(trip, FIELD[step], None)
            _unmark_phone(trip, step)
            trip.updated_by, trip.updated_at = who[:64], datetime.now(timezone.utc)
            return step
    return None


def set_times(db: Session, ro, typed: dict, who: str) -> JobTrip:
    """Times fixed by hand on the job page. Empty clears a time. A typed time is no longer the phone's."""
    trip = trip_for(db, ro, create=True)
    new = {}
    for step in STEPS:
        raw = (typed.get(step) or "").strip()
        if not raw:
            new[step] = None
            continue
        try:
            from app.appointments import PHOENIX
            new[step] = datetime.strptime(raw, "%Y-%m-%dT%H:%M").replace(tzinfo=PHOENIX).astimezone(timezone.utc)
        except ValueError:
            raise ValueError(f"{LABEL[step]} isn't a time.")
    seen = [s for s in STEPS if new[s] is not None]
    if seen and new["left"] is None:
        raise ValueError("Fill in Left shop, or clear the other times.")
    if new["done"] is not None and new["on_site"] is None:
        raise ValueError("Fill in On site before Work done.")
    times = [new[s] for s in seen]
    if times != sorted(times):
        raise ValueError("The times have to go in order: left, on site, work done, back.")
    if len(times) >= 2 and times[-1] - times[0] > timedelta(hours=24):
        raise ValueError("That trip runs over 24 hours. Check the dates.")
    for step in STEPS:
        old = _aware(getattr(trip, FIELD[step]))
        if old != new[step]:
            setattr(trip, FIELD[step], new[step])
            _unmark_phone(trip, step)
    trip.updated_by, trip.updated_at = who[:64], datetime.now(timezone.utc)
    return trip


# ---------------------------------------------------------------- the job site on the map

def set_where(db: Session, ro, address: str, who: str, now: datetime | None = None, fetch=None) -> bool:
    """The job-site address. Looks it up on the map so On site can mark itself. True when found."""
    address = " ".join((address or "").split())[:600]
    if not address:
        raise ValueError("Type the job-site address.")
    trip = trip_for(db, ro, create=True)
    trip.site_address = address
    trip.site_lat = trip.site_lng = trip.site_checked_at = None
    trip.updated_by = who[:64]
    return locate(trip, now, fetch)


def locate(trip, now: datetime | None = None, fetch=None) -> bool:
    """Finds the job site's map point, once per address. True when it has one."""
    if trip.site_lat is not None and trip.site_lng is not None:
        return True
    if not trip.site_address or trip.site_checked_at is not None:
        return False
    trip.site_checked_at = now or datetime.now(timezone.utc)
    point = uhaul_location.geocode(trip.site_address, fetch)
    if point is None:
        return False
    trip.site_lat, trip.site_lng = point
    return True


def arrived(db: Session, ro, lat: float, lng: float, accuracy: float | None, who: str,
            now: datetime | None = None) -> str:
    """The open job page says the phone is at the job site. Stamps On site when it really is close."""
    trip = trip_for(db, ro)
    if trip is None or trip.left_at is None or trip.on_site_at is not None or trip.back_at is not None:
        raise ValueError("This job isn't on the way, so nothing changed.")
    if trip.site_lat is None or trip.site_lng is None:
        raise ValueError("The job site isn't on the map. Tap On site when you get there.")
    if accuracy is not None and accuracy > uhaul_location.WORST_ACCURACY:
        raise ValueError("The phone's location is too rough right now.")
    away = uhaul_location.meters(lat, lng, trip.site_lat, trip.site_lng)
    if away > uhaul_location.ARRIVE_METERS:
        raise ValueError(f"Still about {away / 1609.34:.1f} miles from the job site.")
    now = now or datetime.now(timezone.utc)
    mark(db, ro, "on_site", who, now, phone=True)
    return f"On site at {_local(now)}."


# ---------------------------------------------------------------- what the job page shows

def _span(a, b) -> int | None:
    if a is None or b is None:
        return None
    return max(0, int((_aware(b) - _aware(a)).total_seconds() // 60))


def card(db: Session, ro) -> dict | None:
    """The Port to port card for a mobile job, or None when the job isn't mobile (or this is switched off).
    U-Haul jobs keep their times on the U-Haul page, so they get no card here."""
    if not ready(db):
        return None
    try:
        appt = mobile_appointment(db, ro.id)
        trip = trip_for(db, ro)
    except SQLAlchemyError:
        db.rollback()
        return None
    if appt is None and trip is None:
        return None
    if uhaul.for_job(db, ro.id) is not None:
        return None
    if trip is not None and trip.site_address and trip.site_lat is None and trip.site_checked_at is None:
        try:
            locate(trip)
            db.commit()  # a miss is remembered too, so it isn't looked up on every page load
        except SQLAlchemyError:
            db.rollback()
    address = (trip.site_address if trip else None) or " ".join(((ro.customer.address if ro.customer else "") or "").split()) or ""
    out_m = _span(trip.left_at, trip.on_site_at) if trip else None
    site_m = _span(trip.on_site_at, trip.done_at) if trip else None
    back_m = _span(trip.done_at or trip.on_site_at, trip.back_at) if trip else None
    total_m = _span(trip.left_at, trip.back_at) if trip else None
    travel_m = (out_m + back_m) if out_m is not None and back_m is not None and trip.done_at is not None else None
    from app import pricing
    rate = pricing.rate_for("mobile")
    steps = []
    for step in STEPS:
        when = getattr(trip, FIELD[step]) if trip else None
        steps.append({"step": step, "label": LABEL[step], "at": _local(when, "%a %I:%M %p") if when else "",
                      "edit": uhaul._local(when, "%Y-%m-%dT%H:%M") if when else "", "phone": step in by_phone(trip)})
    return {
        "next": next_step(trip), "steps": steps, "address": address,
        "on_map": bool(trip and trip.site_lat is not None),
        "lat": trip.site_lat if trip else None, "lng": trip.site_lng if trip else None,
        "watch": bool(trip and trip.left_at and not trip.on_site_at and not trip.back_at and trip.site_lat is not None),
        "near": uhaul_location.ARRIVE_METERS,
        "out": hm(out_m), "site": hm(site_m), "back": hm(back_m), "total": hm(total_m),
        "travel": hm(travel_m), "travel_hours": round(travel_m / 60, 2) if travel_m is not None else None,
        "travel_cost": round(travel_m / 60 * rate, 2) if travel_m is not None else None,
        "total_hours": round(total_m / 60, 2) if total_m is not None else None,
        "rate": rate, "booked": appt is not None,
    }


def hm(minutes: int | None) -> str:
    if minutes is None:
        return ""
    h, m = divmod(minutes, 60)
    return f"{h} h {m} min" if h else f"{m} min"


# ---------------------------------------------------------------- the phone's Shortcuts automations

def _who(link) -> str:
    user = link.user
    return ((user.full_name or user.username) if user else link.label or "phone")[:64]


def _job_name(ro) -> str:
    c = ro.customer
    who = " ".join(x for x in ((c.first_name if c else ""), (c.last_name if c else "")) if x).strip()
    return f"job #{ro.id}" + (f" ({who})" if who else "")


def _mobile_waiting(db: Session, now: datetime) -> list:
    """Mobile jobs booked for today (shop time) that haven't left yet."""
    from app.appointment_model import Appointment
    from app.appointments import PHOENIX
    from app.models import RepairOrder
    from app.ro_status_policy import CLOSED_STATUSES
    day = now.astimezone(PHOENIX).date()
    start = datetime(day.year, day.month, day.day, tzinfo=PHOENIX)
    rows = (db.query(Appointment)
            .filter(Appointment.location == "mobile", Appointment.status.in_(ACTIVE_APPOINTMENTS),
                    Appointment.starts_at >= start, Appointment.starts_at < start + timedelta(days=1)).all())
    jobs = []
    for ro_id in sorted({a.repair_order_id for a in rows}):
        ro = db.get(RepairOrder, ro_id)
        if ro is None or ro.status in CLOSED_STATUSES or uhaul.for_job(db, ro.id) is not None:
            continue
        trip = trip_for(db, ro)
        if trip is None or trip.left_at is None:
            jobs.append(ro)
    return jobs


def _mobile_out(db: Session, now: datetime) -> list:
    from app.models import RepairOrder
    out = []
    for trip in db.query(JobTrip).filter(JobTrip.left_at.isnot(None), JobTrip.back_at.is_(None)).all():
        if now - _aware(trip.left_at) <= BACK_WITHIN:
            ro = db.get(RepairOrder, trip.repair_order_id)
            if ro is not None:
                out.append(ro)
    return out


def _uhaul_waiting(db: Session, now: datetime) -> list:
    if not uhaul.ready(db):
        return []
    return [r for r in db.query(uhaul.UhaulRequest).filter(uhaul.UhaulRequest.status == "accepted").all()
            if r.decided_at and now - _aware(r.decided_at) <= LEAVE_WITHIN]


def _uhaul_out(db: Session, now: datetime) -> tuple[list, list]:
    if not uhaul.ready(db):
        return [], []
    recent = lambda r: r.en_route_at and now - _aware(r.en_route_at) <= BACK_WITHIN
    rows = db.query(uhaul.UhaulRequest).filter(uhaul.UhaulRequest.status.in_(("en_route", "on_site", "done"))).all()
    return ([r for r in rows if r.status == "done" and recent(r)],
            [r for r in rows if r.status in ("en_route", "on_site") and recent(r)])


def phone_leave(db: Session, link: PhoneLink, now: datetime | None = None) -> str:
    """The phone left the shop. Stamps Left shop on the one mobile job or U-Haul job waiting to go."""
    now = now or datetime.now(timezone.utc)
    jobs, trips = _mobile_waiting(db, now), _uhaul_waiting(db, now)
    count = len(jobs) + len(trips)
    if count == 0:
        said = "No mobile job is waiting to leave today, so nothing changed."
    elif count > 1:
        said = f"{count} mobile jobs are waiting. Tap Leaving now on the one you're going to."
    elif jobs:
        mark(db, jobs[0], "left", _who(link), now, phone=True)
        said = f"Left the shop for {_job_name(jobs[0])} at {_local(now)}."
    else:
        req = trips[0]
        uhaul.step(req, "en_route", now)
        uhaul_location.mark(req, "en_route")
        said = f"Left the shop for {uhaul_location._name(req)} at {_local(now)}."
    _used(link, said, now)
    return said


def phone_back(db: Session, link: PhoneLink, now: datetime | None = None) -> str:
    """The phone got back to the shop. Stamps Back at shop on the one trip that's out.
    A U-Haul trip needs Work done first (U-Haul bills the repair from it); a mobile job doesn't."""
    now = now or datetime.now(timezone.utc)
    jobs = _mobile_out(db, now)
    done, still_out = _uhaul_out(db, now)
    count = len(jobs) + len(done)
    if count == 1 and jobs:
        mark(db, jobs[0], "back", _who(link), now, phone=True)
        said = f"Back at the shop from {_job_name(jobs[0])} at {_local(now)}."
    elif count == 1:
        req = done[0]
        uhaul.step(req, "back", now)
        uhaul_location.mark(req, "back")
        said = f"Back at the shop from {uhaul_location._name(req)} at {_local(now)}."
    elif count > 1:
        said = f"{count} trips are out. Tap Back at shop on the right one."
    elif still_out:
        said = "The U-Haul job isn't marked Work done yet. Tap Work done, then Back at shop."
    else:
        said = "No trip is out, so nothing changed."
    _used(link, said, now)
    return said


def _used(link, said: str, now: datetime) -> None:
    link.last_used_at, link.last_said = now, said[:200]
