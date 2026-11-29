"""Each shop's own settings for the multi-shop version: labor rates, tax, hours and the rest of Business settings.

Imperial Auto Care (shop 1) keeps its Business settings table and Railway variables exactly as before.
Any other shop keeps its values in shops.settings_json, and never sees Imperial's values: a setting that
shop has not saved falls back to the code default, not to Imperial's. A few platform settings stay shared.

Nothing here does anything while MULTI_SHOP_ENABLED is not "true".
"""
import json
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app import tenancy

# Platform-wide settings that every shop shares (security and the owner's code-change approvals).
GLOBAL_KEYS = {"security_controls", "change_approvals", "legal_review"}
CACHE_SECONDS = 15
TAX_MAX = 0.2  # 20%: anything higher is a typo
_cache: dict = {}
_zones: dict = {}
IMPERIAL_ZONE = ZoneInfo("America/Phoenix")
ZONE_LABELS = {"America/Phoenix": "Arizona time", "America/Los_Angeles": "Pacific time", "America/Denver": "Mountain time",
               "America/Chicago": "Central time", "America/New_York": "Eastern time"}


def other_shop_id() -> int | None:
    """The signed-in shop when it is not Imperial and shops are on, else None."""
    if not tenancy.enabled():
        return None
    shop_id = tenancy.current_shop_id()
    return None if shop_id == tenancy.DEFAULT_SHOP_ID else shop_id


def per_shop(key: str) -> bool:
    return key not in GLOBAL_KEYS


def load(shop_id: int) -> dict:
    now = time.monotonic()
    hit = _cache.get(shop_id)
    if hit and now - hit[0] < CACHE_SECONDS:
        return hit[1]
    values = {}
    try:
        from app.database import SessionLocal
        from app.shop_model import Shop
        with SessionLocal() as db, tenancy.all_shops():
            shop = db.get(Shop, shop_id)
            values = json.loads(shop.settings_json or "{}") if shop else {}
    except Exception:  # missing table or bad JSON: the shop simply has no saved values yet
        values = {}
    values = values if isinstance(values, dict) else {}
    _cache[shop_id] = (now, values)
    return values


def clear_cache():
    _cache.clear()
    _zones.clear()


def zone(shop_id: int | None = None) -> ZoneInfo:
    """The shop's own time zone for booking times and labels. Imperial: Phoenix, unchanged.
    shop_id is the record's own shop (a customer's link has no signed-in shop); else the current shop."""
    if not tenancy.enabled():
        return IMPERIAL_ZONE
    shop_id = shop_id or other_shop_id()
    if not shop_id or shop_id == tenancy.DEFAULT_SHOP_ID:
        return IMPERIAL_ZONE
    now = time.monotonic()
    hit = _zones.get(shop_id)
    if hit and now - hit[0] < CACHE_SECONDS:
        return hit[1]
    shop = _shop(shop_id)
    try:
        found = ZoneInfo(shop.timezone) if shop is not None and shop.timezone else IMPERIAL_ZONE
    except (ZoneInfoNotFoundError, ValueError):
        found = IMPERIAL_ZONE
    _zones[shop_id] = (now, found)
    return found


TERMS_MAX = 5000


def approval_terms(shop_id: int | None) -> str:
    """The terms a customer agrees to when signing an estimate, for the job's own shop. Empty: no terms shown.
    Imperial: its Security settings, unchanged. Another shop: what it saved on its setup page."""
    if not tenancy.enabled() or not shop_id or shop_id == tenancy.DEFAULT_SHOP_ID:
        from app import security_controls
        return security_controls.value("terms_text") if security_controls.value("terms_on_approval_page") else ""
    try:
        saved = json.loads(raw(shop_id, "approval_terms") or "{}")
    except ValueError:
        return ""
    if not isinstance(saved, dict) or saved.get("on") is not True:
        return ""
    return str(saved.get("text") or "").strip()[:TERMS_MAX]


def zone_label(shop_id: int | None = None) -> str:
    """How customers see the zone next to a time: "Arizona time", "Pacific time"."""
    return ZONE_LABELS.get(zone(shop_id).key, "local time")


def raw(shop_id: int, key: str) -> str | None:
    value = load(shop_id).get(key)
    if value is None:
        return None
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True)


def save(db, shop_id: int, key: str, text: str) -> tuple[bool, str | None]:
    """Stores one value in the shop's settings. Returns (changed, old value). Caller commits."""
    from app.shop_model import Shop
    with tenancy.all_shops():
        shop = db.get(Shop, shop_id)
    if shop is None:
        raise ValueError("No such shop")
    try:
        values = json.loads(shop.settings_json or "{}")
    except ValueError:
        values = {}
    values = values if isinstance(values, dict) else {}
    old = values.get(key)
    old_text = None if old is None else (old if isinstance(old, str) else json.dumps(old, sort_keys=True))
    if old_text == text:
        return False, old_text
    values[key] = text
    shop.settings_json = json.dumps(values, sort_keys=True)
    _cache.pop(shop_id, None)
    return True, old_text


def _shop(shop_id: int):
    from app.database import SessionLocal
    from app.shop_model import Shop
    try:
        with SessionLocal() as db, tenancy.all_shops():
            shop = db.get(Shop, shop_id)
            if shop is not None:
                db.expunge(shop)
            return shop
    except Exception:
        return None


DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _clock(text: str) -> str:
    try:
        hour, minute = (int(p) for p in text.split(":"))
    except ValueError:
        return text
    suffix = "AM" if hour < 12 else "PM"
    hour = hour % 12 or 12
    return f"{hour}:{minute:02d} {suffix}".replace(":00 ", " ")


def hours_list(hours: dict) -> list[tuple[str, str]]:
    rows = []
    for i, day in enumerate(DAY_NAMES):
        pair = hours.get(str(i)) if isinstance(hours, dict) else None
        rows.append((day, f"{_clock(pair[0])} – {_clock(pair[1])}" if isinstance(pair, list) and len(pair) == 2 else "Closed"))
    return rows


def business(shop_id: int) -> dict:
    """The website's name, phone, address and hours for another shop, from its own setup. Never Imperial's."""
    shop = _shop(shop_id)
    values = load(shop_id)
    try:
        address = json.loads(values.get("site_address") or "{}")
    except (TypeError, ValueError):
        address = {}
    address = address if isinstance(address, dict) else {}
    try:
        hours = json.loads(values.get("shop_hours") or "{}")
    except (TypeError, ValueError):
        hours = {}
    digits = "".join(c for c in ((shop.phone if shop else "") or "") if c.isdigit())[-10:]
    city, region = str(address.get("city") or ""), str(address.get("region") or "")
    name = shop.name if shop else "Shop"
    return {
        "name": name, "legal_name": name,
        "phone_display": f"({digits[:3]}) {digits[3:6]}-{digits[6:]}" if len(digits) == 10 else ((shop.phone or "") if shop else ""),
        "phone_tel": f"+1{digits}" if len(digits) == 10 else "",
        "email": str(address.get("email") or ""), "street": str(address.get("street") or ""),
        "city": city, "region": region, "postal": str(address.get("postal") or ""),
        "area": ", ".join(p for p in (city, region) if p),
        "hours": hours_list(hours), "imperial": False, "shop_id": shop_id,
        "site_home": f"/s/{shop.slug}" if shop and shop.slug else "/site/",
        "time_label": zone_label(shop_id),
    }


def tax_rate(shop_id: int | None = None) -> float:
    """Sales tax on parts. Imperial: 9.2%, unchanged. Another shop: its own saved rate (0 until it saves one).
    shop_id is the record's own shop (a customer's signing page has no signed-in shop); else the signed-in shop."""
    from app.routes.invoices import SHOP_TAX_RATE  # late import: invoices imports the app's routers
    if not tenancy.enabled():
        return SHOP_TAX_RATE
    shop_id = shop_id or other_shop_id()
    if not shop_id or shop_id == tenancy.DEFAULT_SHOP_ID:
        return SHOP_TAX_RATE
    return parse_tax(raw(shop_id, "tax_rate")) or 0.0


def parse_tax(text) -> float | None:
    """A saved rate as a fraction (0.0875). None when missing or not a sane rate."""
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if 0 <= value <= TAX_MAX else None
