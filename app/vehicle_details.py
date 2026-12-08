"""Year, model, trim and engine filled in from the VIN, and kept filled in.

Jae, Dec 7-8: Dwight's fleet link showed his BMW as "X1/X3 (confirm)" and neither car had a year, though both
VINs were on file. "Those things should be updated regularly." So a vehicle with a VIN gets its missing details
from NHTSA's free VIN decoder (vpic.nhtsa.dot.gov, the same one the vehicle form already uses in the browser):

- only blanks are filled, plus a model the shop marked unsure (it says "confirm", "?" or "unknown");
- a value someone typed is never replaced;
- if the decoder's make disagrees with the make on file, nothing changes (the VIN may be mistyped) and the
  vehicle is skipped from then on until someone edits it;
- each fill adds one dated line to the vehicle's notes, so the office sees where the year came from.

It runs every six hours in the background (and once at startup) over vehicles that still have a gap, and the
assistant can run it for one vehicle. Nothing here texts or emails anyone.
"""
import logging
import re
import threading
from datetime import datetime, timezone

import httpx

log = logging.getLogger(__name__)

DECODE_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/decodevinvalues/{vin}?format=json"
VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
UNSURE_RE = re.compile(r"confirm|\?|\bunknown\b|\bnone\b|\btbd\b", re.I)
SWEEP_EVERY_SECONDS = 6 * 3600
SWEEP_BATCH = 40
NOTE_MARK = "from the VIN (NHTSA)"
KEEP_CAPS = {"BMW", "GMC", "RAM", "MINI", "KIA", "FIAT", "SRT", "AMC"}

_skip: set[int] = set()   # vehicles whose VIN didn't decode or didn't match; cleared on restart
_lock = threading.Lock()


def clean_vin(value) -> str:
    return re.sub(r"[\s-]", "", str(value or "")).upper()


def _blank(value) -> bool:
    return str(value or "").strip().lower() in ("", "none", "unknown", "null")


def unsure_model(value) -> bool:
    return _blank(value) or bool(UNSURE_RE.search(str(value or "")))


def needs(vehicle) -> bool:
    """True when the vehicle has a usable VIN and something the decoder could fill."""
    if not VIN_RE.match(clean_vin(vehicle.vin)):
        return False
    return (vehicle.year is None or _blank(vehicle.make) or unsure_model(vehicle.model)
            or _blank(vehicle.trim) or _blank(vehicle.engine))


def _make_name(raw: str) -> str:
    raw = (raw or "").strip()
    if raw.upper() in KEEP_CAPS:
        return raw.upper()
    return " ".join(w.capitalize() for w in raw.split()) if raw.isupper() else raw


def engine_text(row: dict) -> str:
    """"2.0L 4-cyl Turbo" from the decoder's row, or ""."""
    parts = []
    try:
        litres = float(row.get("DisplacementL") or 0)
    except ValueError:
        litres = 0
    if litres > 0:
        parts.append(f"{litres:.1f}L")
    cyl = str(row.get("EngineCylinders") or "").strip()
    if cyl.isdigit():
        parts.append(f"{cyl}-cyl")
    turbo = str(row.get("Turbo") or "").strip().lower()
    if turbo == "yes":
        parts.append("Turbo")
    fuel = str(row.get("FuelTypePrimary") or "").lower()
    if "diesel" in fuel:
        parts.append("Diesel")
    elif "electric" in fuel and parts:
        parts.append("Hybrid")
    return " ".join(parts)[:64]


def decode(vin: str, client: httpx.Client | None = None) -> dict | None:
    """The decoder's answer as {"year", "make", "model", "trim", "engine"}, or None when the VIN doesn't decode."""
    vin = clean_vin(vin)
    if not VIN_RE.match(vin):
        return None
    get = (client or httpx).get
    r = get(DECODE_URL.format(vin=vin), timeout=20.0)
    r.raise_for_status()
    rows = (r.json() or {}).get("Results") or []
    if not rows:
        return None
    row = rows[0]
    codes = {c.strip() for c in str(row.get("ErrorCode") or "").split(",")}
    if "1" in codes or "11" in codes or "400" in codes:  # bad check digit, bad model year, bad VIN: likely a typo
        return None
    year = str(row.get("ModelYear") or "").strip()
    out = {
        "year": int(year) if year.isdigit() and 1950 <= int(year) <= datetime.now().year + 2 else None,
        "make": _make_name(row.get("Make") or ""),
        "model": str(row.get("Model") or "").strip()[:128],
        "trim": str(row.get("Trim") or row.get("Series") or "").strip()[:64],
        "engine": engine_text(row),
    }
    if not out["make"] or not out["model"]:
        return None
    return out


def apply(vehicle, found: dict) -> list[str]:
    """Fill the vehicle from a decode. Returns the fields changed, in words; [] when nothing changed or when the
    makes disagree (then the vehicle is left alone)."""
    if not found:
        return []
    have_make = str(vehicle.make or "").strip()
    if have_make and not _blank(have_make) and have_make.lower() != found["make"].lower():
        return []
    changed = []
    if vehicle.year is None and found["year"]:
        vehicle.year = found["year"]
        changed.append(f"year {found['year']}")
    if _blank(vehicle.make):
        vehicle.make = found["make"]
        changed.append(f"make {found['make']}")
    if unsure_model(vehicle.model) and found["model"]:
        old = str(vehicle.model or "").strip()
        vehicle.model = found["model"]
        changed.append(f"model {found['model']}" + (f' (was "{old}")' if old else ""))
    if _blank(vehicle.trim) and found["trim"]:
        vehicle.trim = found["trim"]
        changed.append(f"trim {found['trim']}")
    if _blank(vehicle.engine) and found["engine"]:
        vehicle.engine = found["engine"]
        changed.append(f"engine {found['engine']}")
    if changed:
        stamp = datetime.now(timezone.utc).strftime("%b %d, %Y").replace(" 0", " ")
        line = f"{stamp}: filled {NOTE_MARK}: {', '.join(changed)}."
        vehicle.notes = (f"{vehicle.notes.rstrip()}\n{line}" if (vehicle.notes or "").strip() else line)[:4000]
    return changed


def refresh_one(db, vehicle, client: httpx.Client | None = None) -> dict:
    """Decode and fill one vehicle. Caller commits. {"vehicle_id", "changed": [...], "result"}."""
    if not needs(vehicle):
        return {"vehicle_id": vehicle.id, "changed": [], "result": "nothing to fill"}
    try:
        found = decode(vehicle.vin, client)
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("vehicle_details decode failed vehicle=%s: %s", vehicle.id, type(exc).__name__)
        return {"vehicle_id": vehicle.id, "changed": [], "result": "decoder not reachable, try later"}
    if found is None:
        _skip.add(vehicle.id)
        return {"vehicle_id": vehicle.id, "changed": [], "result": "VIN didn't decode; check it"}
    changed = apply(vehicle, found)
    if not changed:
        if str(vehicle.make or "").strip().lower() not in ("", found["make"].lower()):
            _skip.add(vehicle.id)
            return {"vehicle_id": vehicle.id, "changed": [],
                    "result": f"VIN decodes as {found['make']}, not {vehicle.make}; left alone, check the VIN"}
        return {"vehicle_id": vehicle.id, "changed": [], "result": "decoder had nothing more to add"}
    return {"vehicle_id": vehicle.id, "changed": changed, "result": "filled"}


def sweep(db, client: httpx.Client | None = None, limit: int = SWEEP_BATCH) -> list[dict]:
    """Every vehicle with a VIN and a gap, up to `limit` per run. Commits."""
    from app.models import Vehicle
    rows = (db.query(Vehicle).filter(Vehicle.vin.isnot(None)).order_by(Vehicle.id.desc()).all())
    done = []
    for v in rows:
        if len(done) >= limit:
            break
        if v.id in _skip or not needs(v):
            continue
        result = refresh_one(db, v, client)
        if result["result"] == "decoder had nothing more to add":
            _skip.add(v.id)  # trim or engine the decoder doesn't know; don't ask again every run
        done.append(result)
    db.commit()
    return done


def run_sweep() -> None:
    from app.database import SessionLocal
    if not _lock.acquire(blocking=False):
        return
    try:
        with SessionLocal() as db, httpx.Client() as client:
            results = sweep(db, client)
            filled = [r for r in results if r["changed"]]
            if filled:
                log.info("vehicle_details filled %s vehicle(s): %s", len(filled),
                         "; ".join(f"{r['vehicle_id']}: {', '.join(r['changed'])}" for r in filled))
    except Exception:  # noqa: BLE001  (a decoder problem must never stop the dashboard)
        log.warning("vehicle_details sweep failed", exc_info=True)
    finally:
        _lock.release()
