"""Each shop's own settings for the multi-shop version: labor rates, tax, hours and the rest of Business settings.

Imperial Auto Care (shop 1) keeps its Business settings table and Railway variables exactly as before.
Any other shop keeps its values in shops.settings_json, and never sees Imperial's values: a setting that
shop has not saved falls back to the code default, not to Imperial's. A few platform settings stay shared.

Nothing here does anything while MULTI_SHOP_ENABLED is not "true".
"""
import json
import time

from app import tenancy

# Platform-wide settings that every shop shares (security and the owner's code-change approvals).
GLOBAL_KEYS = {"security_controls", "change_approvals", "legal_review"}
CACHE_SECONDS = 15
TAX_MAX = 0.2  # 20%: anything higher is a typo
_cache: dict = {}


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
