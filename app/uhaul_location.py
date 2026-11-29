"""Automatic leave, on-site and back-at-shop times for U-Haul jobs, from the tech's phone. Phase 1.

- Leaving the shop and getting back: an iPhone Shortcuts automation (Leave and Arrive at the shop) posts to
  the tech's private phone link. The links and that logic live in app.port_times, which covers every mobile
  job, U-Haul trips included.
- On site: while the U-Haul page is open on the phone with location allowed ("While using"), the page stamps
  On site once the phone is within ARRIVE_METERS of the unit's address.

Only the stamped times are kept, plus which of them the phone stamped. No trail of where anyone went is
stored. Every time stays editable on the bill-out sheet, and Undo clears a wrong stamp.
"""
import math
from datetime import datetime, timedelta, timezone

import httpx

from app import uhaul

ARRIVE_METERS = 250          # within this of the unit's address counts as on site
WORST_ACCURACY = 300         # a phone fix vaguer than this (meters) is ignored
LEAVE_WITHIN = timedelta(hours=12)  # a job taken longer ago than this isn't the one being left for
BACK_WITHIN = timedelta(hours=18)   # a trip that left longer ago than this isn't the one coming back
GEOCODER = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"


# ---------------------------------------------------------------- which steps the phone stamped

def by_phone(req) -> set:
    return {s for s in (req.auto_steps or "").split(",") if s}


def mark(req, stage: str) -> None:
    req.auto_steps = ",".join(sorted(by_phone(req) | {stage}))


def unmark(req, stage: str) -> None:
    left = by_phone(req) - {stage}
    req.auto_steps = ",".join(sorted(left)) or None


def _name(req) -> str:
    if req.kind == "roadside":
        return f"the roadside call for {req.customer_name or 'a U-Haul customer'}"
    return f"repair PO {req.rpo_number}"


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
