"""Automatic leave, on-site and back-at-shop times for U-Haul jobs, from the tech's phone. Phase 1.

- Leaving the shop and getting back: an iPhone Shortcuts automation (Leave and Arrive at the shop) posts to
  the tech's private phone link. The dashboard stamps Leaving now or Back at shop only when exactly one U-Haul
  job fits, and says so in the answer the Shortcut shows.
- On site: while the U-Haul page is open on the phone with location allowed ("While using"), the page stamps
  On site once the phone is within ARRIVE_METERS of the unit's address.

Only the stamped times are kept, plus which of them the phone stamped. No trail of where anyone went is
stored. Every time stays editable on the bill-out sheet, and Undo clears a wrong stamp.
"""
import hashlib
import hmac
import math
import secrets
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Session, relationship

from app import uhaul
from app.database import Base

ARRIVE_METERS = 250          # within this of the unit's address counts as on site
WORST_ACCURACY = 300         # a phone fix vaguer than this (meters) is ignored
LEAVE_WITHIN = timedelta(hours=12)  # a job taken longer ago than this isn't the one being left for
BACK_WITHIN = timedelta(hours=18)   # a trip that left longer ago than this isn't the one coming back
GEOCODER = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"


class UhaulPhoneLink(Base):
    """A private link one phone's Shortcuts automations post to. Only a hash of it is stored."""
    __tablename__ = "uhaul_phone_links"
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


# ---------------------------------------------------------------- phone links

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_link(db: Session, user, label: str, who: str) -> tuple[UhaulPhoneLink, str]:
    """Makes a link for one person's phone. The token is shown once and never stored."""
    token = secrets.token_urlsafe(24)
    link = UhaulPhoneLink(user_id=user.id, label=(label or user.full_name or user.username)[:64],
                          token_hash=_hash(token), created_by=who[:64])
    db.add(link)
    db.flush()
    return link, token


def find_link(db: Session, token: str) -> UhaulPhoneLink | None:
    token = (token or "").strip()
    if len(token) < 20:
        return None
    link = db.query(UhaulPhoneLink).filter(UhaulPhoneLink.token_hash == _hash(token)).first()
    if link is None or link.revoked_at is not None or not hmac.compare_digest(link.token_hash, _hash(token)):
        return None
    return link


def links(db: Session) -> list:
    return db.query(UhaulPhoneLink).order_by(UhaulPhoneLink.revoked_at.isnot(None), UhaulPhoneLink.id.desc()).all()


# ---------------------------------------------------------------- which steps the phone stamped

def by_phone(req) -> set:
    return {s for s in (req.auto_steps or "").split(",") if s}


def mark(req, stage: str) -> None:
    req.auto_steps = ",".join(sorted(by_phone(req) | {stage}))


def unmark(req, stage: str) -> None:
    left = by_phone(req) - {stage}
    req.auto_steps = ",".join(sorted(left)) or None


def _who(link) -> str:
    user = link.user
    return ((user.full_name or user.username) if user else link.label or "phone")[:64]


def _name(req) -> str:
    if req.kind == "roadside":
        return f"the roadside call for {req.customer_name or 'a U-Haul customer'}"
    return f"repair PO {req.rpo_number}"


def phone_leave(db: Session, link: UhaulPhoneLink, now: datetime | None = None) -> str:
    """The phone left the shop. Stamps Leaving now on the one U-Haul job that was taken and not started."""
    now = now or datetime.now(timezone.utc)
    waiting = [r for r in db.query(uhaul.UhaulRequest).filter(uhaul.UhaulRequest.status == "accepted").all()
               if r.decided_at and now - uhaul._aware(r.decided_at) <= LEAVE_WITHIN]
    if not waiting:
        said = "No U-Haul job is waiting to leave, so nothing changed."
    elif len(waiting) > 1:
        said = f"{len(waiting)} U-Haul jobs are waiting. Tap Leaving now on the one you're going to."
    else:
        req = waiting[0]
        uhaul.step(req, "en_route", now)
        mark(req, "en_route")
        said = f"Left the shop for {_name(req)} at {uhaul._local(now, '%I:%M %p').lstrip('0')}."
    _used(link, said, now)
    return said


def phone_back(db: Session, link: UhaulPhoneLink, now: datetime | None = None) -> str:
    """The phone got back to the shop. Stamps Back at shop on the one U-Haul trip whose work is done."""
    now = now or datetime.now(timezone.utc)
    recent = lambda r: r.en_route_at and now - uhaul._aware(r.en_route_at) <= BACK_WITHIN
    rows = db.query(uhaul.UhaulRequest).filter(uhaul.UhaulRequest.status.in_(("en_route", "on_site", "done"))).all()
    done = [r for r in rows if r.status == "done" and recent(r)]
    still_out = [r for r in rows if r.status in ("en_route", "on_site") and recent(r)]
    if len(done) == 1:
        req = done[0]
        uhaul.step(req, "back", now)
        mark(req, "back")
        said = f"Back at the shop from {_name(req)} at {uhaul._local(now, '%I:%M %p').lstrip('0')}."
    elif len(done) > 1:
        said = f"{len(done)} U-Haul trips are done. Tap Back at shop on the right one."
    elif still_out:
        said = "The U-Haul job isn't marked Work done yet. Tap Work done, then Back at shop."
    else:
        said = "No U-Haul trip is out, so nothing changed."
    _used(link, said, now)
    return said


def _used(link, said: str, now: datetime) -> None:
    link.last_used_at, link.last_said = now, said[:200]


# ---------------------------------------------------------------- the unit's place on the map

def geocode(address: str, fetch=None) -> tuple[float, float] | None:
    """The unit's address to a map point, from the US Census geocoder (free, no key). None if not found."""
    line = " ".join((address or "").split())[:300]
    if len(line) < 8 or not any(ch.isdigit() for ch in line):
        return None
    try:
        if fetch is not None:
            data = fetch(line)
        else:
            r = httpx.get(GEOCODER, params={"address": line, "benchmark": "Public_AR_Current", "format": "json"},
                          timeout=5.0)
            r.raise_for_status()
            data = r.json()
        matches = ((data or {}).get("result") or {}).get("addressMatches") or []
        if not matches:
            return None
        point = matches[0].get("coordinates") or {}
        lat, lng = float(point["y"]), float(point["x"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return lat, lng


def locate(req, now: datetime | None = None, fetch=None) -> bool:
    """Finds the unit's map point from its address, once per address. True when it has one."""
    if req.site_lat is not None and req.site_lng is not None:
        return True
    if not req.location or req.site_checked_at is not None:
        return False
    req.site_checked_at = now or datetime.now(timezone.utc)
    point = geocode(req.location, fetch)
    if point is None:
        return False
    req.site_lat, req.site_lng = point
    return True


def set_where(req, address: str, now: datetime | None = None, fetch=None) -> bool:
    """The office typed the unit's address (from U-Haul's page). Looks it up again."""
    address = " ".join((address or "").split())[:600]
    if not address:
        raise ValueError("Type the unit's address.")
    req.location = address
    req.site_lat = req.site_lng = req.site_checked_at = None
    return locate(req, now, fetch)


def meters(lat1, lng1, lat2, lng2) -> float:
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def arrived(req, lat: float, lng: float, accuracy: float | None, now: datetime | None = None) -> str:
    """The open U-Haul page says the phone is at the unit. Stamps On site when it really is close."""
    if req.status != "en_route":
        raise ValueError("This job isn't on the way, so nothing changed.")
    if req.site_lat is None or req.site_lng is None:
        raise ValueError("The unit's address isn't on the map. Tap On site when you get there.")
    if accuracy is not None and accuracy > WORST_ACCURACY:
        raise ValueError("The phone's location is too rough right now.")
    away = meters(lat, lng, req.site_lat, req.site_lng)
    if away > ARRIVE_METERS:
        raise ValueError(f"Still about {away / 1609.34:.1f} miles from the unit.")
    now = now or datetime.now(timezone.utc)
    uhaul.step(req, "on_site", now)
    mark(req, "on_site")
    return f"On site at {uhaul._local(now, '%I:%M %p').lstrip('0')}."
