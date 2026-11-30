"""Inspection checklists by vehicle: a Civic, a diesel pickup, a U-Haul unit and a semi each get their own list.

The job page picks a list from the vehicle (and the customer, for U-Haul) and staff can switch it per job.
The lists are the owner's to change on /settings/inspection-checklists. They are saved in Business settings
(key "inspection_checklists") as JSON; with nothing saved, the drafts below are used. A job's switched list
is kept in Business settings too (key "inspection_checklist_picks", {job id: list key}), so there is no new
table or column. Nothing here texts anyone or changes a price.

The car list is the same 10 areas every job had before, so cars look the same as they did.
The other lists are drafts for the owner to edit (Nov 29 2026). The owner okayed the diesel list and said gas vehicles
must never get diesel options (Nov 29 2026): a list marked diesel is never picked for, or offered on, a gas vehicle.
"""
import json
import re

from app import business_settings

SETTING = "inspection_checklists"
PICKS = "inspection_checklist_picks"
MAX_LISTS = 12
MAX_ITEMS = 30
MAX_PICKS = 1000

CAR = ("Tires and tread", "Brakes", "Fluids and leaks", "Belts and hoses", "Battery and charging",
       "Lights and wipers", "Steering and suspension", "Filters", "Exhaust", "Warning lights")

DEFAULTS = [
    {"key": "car", "name": "Car and light truck", "items": list(CAR)},
    {"key": "diesel", "name": "Diesel pickup", "diesel": True, "items": [
        "Tires and tread", "Brakes", "Steering, front end and suspension", "Engine oil and coolant",
        "Fuel filters and water separator", "Air filter and intake", "Turbo and boost leaks",
        "Injectors and fuel leaks", "Cooling system and EGR cooler", "Exhaust, DPF and DEF",
        "Belts and hoses", "Battery and charging", "Glow plugs or grid heater",
        "Transmission fluid and leaks", "Lights and wipers", "Warning lights and codes"]},
    {"key": "sprinter", "name": "Sprinter and European van", "diesel": True, "items": [
        "Tires and tread", "Brakes", "Parking brake", "Steering and suspension", "Engine oil and coolant",
        "Transmission, axle and power steering fluids", "Fuel filter, water separator and fuel leaks",
        "Air filter and cabin filters", "Injector seals", "Intake, EGR and boost leaks",
        "Exhaust, DPF and AdBlue/DEF", "Glow plugs", "Belts and hoses", "Battery and charging",
        "Front and rear A/C and heat", "Lights, wipers and washers", "Seat belts, doors and body",
        "Warning lights and codes"]},
    {"key": "uhaul", "name": "U-Haul fleet", "items": [
        "Tires and tread", "Wheels and lug nuts", "Brakes", "Parking brake", "Steering and suspension",
        "Fluids and leaks", "Belts and hoses", "Battery and charging", "Lights and reflectors",
        "Mirrors, glass and wipers", "Horn, seat belts and doors", "Cargo box, roll-up door and ramp",
        "Hitch, wiring and trailer plug", "A/C and heat", "Exhaust", "Warning lights and codes"]},
    {"key": "semi", "name": "Semi / 18-wheeler", "diesel": True, "items": [
        "Steer, drive and trailer tires", "Wheels, lug nuts and hubs", "Brakes, chambers and slack adjusters",
        "Parking brake", "Air system, compressor and low-air warning", "Glad hands and trailer air and electric lines",
        "Steering gear, kingpins, drag link and tie rods", "Springs, air bags and shocks", "Frame and crossmembers",
        "Fifth wheel and locks", "Engine oil, coolant and leaks", "Fuel tanks, filters and fuel leaks",
        "Belts and hoses", "Batteries and charging", "Exhaust, DPF and DEF",
        "Lights, reflectors and mud flaps", "Mirrors, glass and wipers", "Horn and emergency equipment",
        "Warning lights and codes"]},
]

UHAUL_RE = re.compile(r"u[\s-]?haul", re.I)
SPRINTER_RE = re.compile(r"sprinter|crafter", re.I)
SEMI_MAKES = re.compile(r"freightliner|kenworth|peterbilt|\bmack\b|international|navistar|western\s*star", re.I)
DIESEL_RE = re.compile(r"diesel|power\s*stroke|cummins|duramax|ecodiesel|\btdi\b|\bcdi\b|\bom6\d\d|\bdsl\b|turbo\s*d\b", re.I)


class Invalid(ValueError):
    pass


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").casefold()).strip("-")[:40] or "list"


def clean_items(items) -> list[str]:
    out, seen = [], set()
    for item in items or []:
        text = " ".join(str(item).split())[:80]
        if text and text.casefold() not in seen:
            seen.add(text.casefold())
            out.append(text)
    return out[:MAX_ITEMS]


def clean(lists) -> list[dict]:
    out, keys = [], set()
    for row in lists or []:
        if not isinstance(row, dict):
            continue
        name = " ".join(str(row.get("name") or "").split())[:60]
        items = clean_items(row.get("items"))
        if not name or not items:
            continue
        key = slug(row.get("key") or name)
        while key in keys:
            key = f"{key}-2"
        keys.add(key)
        out.append({"key": key, "name": name, "items": items, "diesel": bool(row.get("diesel"))})
    return out[:MAX_LISTS]


def lists() -> list[dict]:
    """The owner's saved lists, else the drafts. Never empty."""
    try:
        saved = clean(json.loads(business_settings.raw(SETTING) or "null"))
    except (ValueError, TypeError):
        saved = []
    return saved or clean(DEFAULTS)


def by_key(key: str) -> dict | None:
    return next((c for c in lists() if c["key"] == key), None)


def is_gas(ro) -> bool:
    """True when the vehicle's engine is filled in and isn't a diesel (2.0L I4, 6.2L V8, EcoBoost...).
    A blank engine is unknown, not gas, so every list stays on offer."""
    vehicle = getattr(ro, "vehicle", None)
    engine = ((getattr(vehicle, "engine", None) or "") if vehicle else "").strip()
    model = " ".join(filter(None, [getattr(vehicle, "model", None), getattr(vehicle, "trim", None)])) if vehicle else ""
    if DIESEL_RE.search(f"{engine} {model}"):
        return False
    return bool(engine) and engine.casefold() not in ("unknown", "none", "n/a")


def choices_for(ro) -> list[dict]:
    """The lists staff can pick on this job: no diesel lists on a gas vehicle."""
    available = lists()
    if is_gas(ro):
        gas_only = [c for c in available if not c.get("diesel")]
        return gas_only or available[:1]
    return available


def auto_key(ro) -> str:
    """Which list fits the job's vehicle: U-Haul by the customer, then Sprinter, semi, diesel, else car."""
    customer = getattr(ro, "customer", None)
    who = " ".join(filter(None, [getattr(customer, "fleet_name", None), getattr(customer, "first_name", None),
                                 getattr(customer, "last_name", None)])) if customer else ""
    vehicle = getattr(ro, "vehicle", None)
    make = (getattr(vehicle, "make", None) or "") if vehicle else ""
    model = " ".join(filter(None, [getattr(vehicle, "model", None), getattr(vehicle, "trim", None)])) if vehicle else ""
    engine = (getattr(vehicle, "engine", None) or "") if vehicle else ""
    if UHAUL_RE.search(who):
        return "uhaul"
    if is_gas(ro):
        return "car"
    if SPRINTER_RE.search(model):
        return "sprinter"
    if SEMI_MAKES.search(make) or (re.search(r"volvo", make, re.I) and re.search(r"\bv(nl|nr|hd|nm)", model, re.I)):
        return "semi"
    if DIESEL_RE.search(f"{engine} {model}"):
        return "diesel"
    return "car"


def _picks() -> dict:
    try:
        value = json.loads(business_settings.raw(PICKS) or "{}")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def for_job(ro) -> dict:
    """The list the job uses: staff's pick if it still exists, else the auto pick, else the first list.
    Adds "auto" (the key the vehicle points to) and "picked" (True when staff switched it)."""
    available = choices_for(ro)
    keys = {c["key"]: c for c in available}
    auto = auto_key(ro)
    picked = _picks().get(str(ro.id))
    if picked in keys:
        chosen, was_picked = keys[picked], True
    else:
        chosen, was_picked = keys.get(auto) or available[0], False
    return {**chosen, "auto": auto, "picked": was_picked}


def pick(db, ro, key: str, actor: str) -> bool:
    """Switches the job to a list; picking the list the vehicle points to clears the switch. Caller commits."""
    if key not in {c["key"] for c in choices_for(ro)}:
        raise Invalid("Pick one of the checklists. Diesel lists aren't offered on a gas vehicle.")
    picks = _picks()
    if key == auto_key(ro):
        picks.pop(str(ro.id), None)
    else:
        picks[str(ro.id)] = key
    if len(picks) > MAX_PICKS:  # oldest jobs drop off first
        picks = dict(sorted(picks.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0)[-MAX_PICKS:])
    return business_settings.save(db, PICKS, json.dumps(picks, sort_keys=True), actor)


def parse_form(form) -> list[dict]:
    """The settings page: name_{i}, items_{i} (one per line), key_{i}, remove_{i}; one blank row adds a list."""
    rows, i = [], 0
    while f"name_{i}" in form and i <= MAX_LISTS:
        if not form.get(f"remove_{i}"):
            name = (form.get(f"name_{i}") or "").strip()
            items = (form.get(f"items_{i}") or "").splitlines()
            if name and not clean_items(items):
                raise Invalid(f"{name} needs at least one area.")
            if clean_items(items) and not name:
                raise Invalid("Give each checklist a name.")
            rows.append({"key": form.get(f"key_{i}") or name, "name": name, "items": items,
                         "diesel": bool(form.get(f"diesel_{i}"))})
        i += 1
    value = clean(rows)
    if not value:
        raise Invalid("Keep at least one checklist.")
    return value
