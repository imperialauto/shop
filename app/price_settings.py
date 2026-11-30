"""Shop prices the owner can have Claude change by asking: labor rates, shop supplies and website booking prices.

The same saved settings as the Business settings page (app/routes/business_settings_page.py), with the
same limits, so a change made here shows on that page and the page's change history keeps the old and
new value with who made it. Read by the assistant API (app/routes/agent_api.py); changing needs the
"settings:prices" permission, which is off until the owner ticks it.

What a change does:
* labor rates: used for labor lines added from then on. Lines already on an estimate keep their price.
* shop supplies: the automatic line follows the new rule on draft estimates the next time their lines
  change; estimates already sent to the customer are never touched.
* booking prices: what the website shows and charges for online bookings. The oil change special shows
  on the site once it has a price, and leaves the site if its price is taken off.
Nothing here texts, emails or charges anyone.
"""
import json

from app import business_settings, pricing, shop_supplies
from app.public_site import (BOOKABLE_SERVICES, MOBILE_OK_SERVICES, VEHICLE_CLASSES, approved_bookable_services,
                             service_catalog)

SERVICES = {s.slug: s for s in BOOKABLE_SERVICES}
MAX_PRICE = 100000.0


class Invalid(ValueError):
    pass


def _money(value, label: str, low: float, high: float) -> float:
    try:
        number = round(float(value), 2)
    except (TypeError, ValueError):
        raise Invalid(f"{label}: enter a number.") from None
    if not low <= number <= high:
        raise Invalid(f"{label}: use {low:g} to {high:g}.")
    return number


def snapshot() -> dict:
    """Every price this tool can change, as the dashboard and website use them right now."""
    rates = pricing.rates()
    rule = shop_supplies.rules()
    catalog = service_catalog()
    shown = {s.slug for s in approved_bookable_services()}
    booking = []
    for s in BOOKABLE_SERVICES:
        entry = catalog.get(s.slug) if isinstance(catalog.get(s.slug), dict) else {}
        booking.append({
            "service": s.slug, "name": s.name, "per": s.per or None,
            "price": entry.get("price"), "price_type": entry.get("price_type", s.price_type),
            "tiers": (entry.get("tiers") or {}) if s.per else {},
            "mobile_price": entry.get("mobile_price") if s.slug in MOBILE_OK_SERVICES else None,
            "on_website": s.slug in shown,
        })
    return {
        "labor_rates": {k: {"label": label, "amount": rates[k]} for k, label in pricing.RATE_LABELS.items()},
        "shop_supplies": {"on": rule["on"], "percent": round(rule["rate"] * 100, 4), "cap": rule["cap"],
                          "no_cap": rule["cap"] is None},
        "booking_prices": booking,
        "vehicle_classes": VEHICLE_CLASSES,
    }


def _rates_change(new: dict) -> tuple[dict, list[str]]:
    current = pricing.rates()
    saved = {k: current[k] for k in pricing.RATE_LABELS}
    notes = []
    for key, value in new.items():
        if key not in pricing.RATE_LABELS:
            raise Invalid(f"Unknown labor rate {key!r}. Use one of: {', '.join(pricing.RATE_LABELS)}.")
        amount = _money(value, pricing.RATE_LABELS[key], 0, 1000)
        if amount != saved[key]:
            notes.append(f"{pricing.RATE_LABELS[key]}: ${saved[key]:,.2f} -> ${amount:,.2f}")
            saved[key] = amount
    return saved, notes


def _supplies_change(on, percent, cap, no_cap) -> tuple[dict, list[str]]:
    rule = shop_supplies.rules()
    new = {"on": rule["on"], "rate": rule["rate"], "cap": rule["cap"], "waived": rule["waived"]}
    notes = []
    if on is not None and bool(on) != rule["on"]:
        new["on"] = bool(on)
        notes.append(f"Shop supplies: {'on' if on else 'off'}")
    if percent is not None:
        rate = round(_money(percent, "Shop supplies percent", 0.5, 50) / 100, 6)
        if rate != rule["rate"]:
            new["rate"] = rate
            notes.append(f"Shop supplies percent: {rule['rate'] * 100:g}% -> {rate * 100:g}%")
    if no_cap and cap is not None:
        raise Invalid("Shop supplies: send a cap or no cap, not both.")
    if no_cap and rule["cap"] is not None:
        new["cap"] = None
        notes.append(f"Shop supplies cap: ${rule['cap']:g} -> no cap")
    elif cap is not None:
        amount = _money(cap, "Shop supplies most per job", 0, 1000)
        if amount != rule["cap"]:
            new["cap"] = amount
            old = "no cap" if rule["cap"] is None else f"${rule['cap']:g}"
            notes.append(f"Shop supplies cap: {old} -> ${amount:g}")
    return new, notes


def _booking_change(changes: list[dict]) -> tuple[dict, list[str]]:
    catalog = {k: dict(v) for k, v in service_catalog().items() if isinstance(v, dict)}
    notes = []
    for change in changes:
        slug = change.get("service")
        service = SERVICES.get(slug)
        if service is None:
            raise Invalid(f"Unknown booking service {slug!r}. Use one of: {', '.join(SERVICES)}.")
        entry = catalog.get(slug) or {"minutes": service.minutes, "price_type": service.price_type,
                                      "mobile": service.mobile}
        before = json.dumps(entry, sort_keys=True)
        if change.get("remove_price"):
            if change.get("price") is not None or change.get("tiers"):
                raise Invalid(f"{service.name}: send a price or remove it, not both.")
            entry.pop("price", None)
            entry.pop("tiers", None)
        if change.get("price") is not None:
            if service.per:
                raise Invalid(f"{service.name} is priced by vehicle type: send tiers "
                              f"({', '.join(VEHICLE_CLASSES)}).")
            entry["price"] = _money(change["price"], f"{service.name} price", 0, MAX_PRICE)
        if change.get("tiers"):
            if not service.per:
                raise Invalid(f"{service.name} has one price: send price, not tiers.")
            tiers = dict(entry.get("tiers") or {})
            for key, value in change["tiers"].items():
                if key not in VEHICLE_CLASSES:
                    raise Invalid(f"Unknown vehicle type {key!r}. Use one of: {', '.join(VEHICLE_CLASSES)}.")
                tiers[key] = _money(value, f"{service.name} {VEHICLE_CLASSES[key]} price", 0, MAX_PRICE)
            entry["tiers"] = tiers
            entry["price_type"] = "starting"
        if change.get("price_type") is not None:
            if change["price_type"] not in ("exact", "starting"):
                raise Invalid(f"{service.name}: price type is exact or starting.")
            if service.per and change["price_type"] != "starting":
                raise Invalid(f"{service.name} is always a starting price.")
            entry["price_type"] = change["price_type"]
        if change.get("mobile_price") is not None:
            if slug not in MOBILE_OK_SERVICES or service.per:
                raise Invalid(f"{service.name} has no separate at-your-location price.")
            entry["mobile_price"] = _money(change["mobile_price"], f"{service.name} at-your-location price", 0, MAX_PRICE)
        if json.dumps(entry, sort_keys=True) != before:
            catalog[slug] = entry
            notes.append(f"{service.name}: {_describe(json.loads(before))} -> {_describe(entry)}")
    return catalog, notes


def _describe(entry: dict) -> str:
    if entry.get("tiers"):
        return ", ".join(f"{k} ${v:,.2f}" for k, v in sorted(entry["tiers"].items()))
    if entry.get("price") is None:
        return "no price"
    text = f"${entry['price']:,.2f}" + (" starting" if entry.get("price_type") == "starting" else "")
    if entry.get("mobile_price") is not None:
        text += f", at your location ${entry['mobile_price']:,.2f}"
    return text


def apply(db, *, labor_rates=None, supplies_on=None, supplies_percent=None, supplies_cap=None,
          supplies_no_cap=False, booking_prices=None, actor: str) -> list[str]:
    """Checks everything first, then saves. Returns what changed (empty when nothing did). Caller commits
    and then calls business_settings.clear_cache()."""
    planned = []
    notes: list[str] = []
    if labor_rates:
        value, n = _rates_change(labor_rates)
        if n:
            planned.append(("labor_rates", value))
            notes += n
    if supplies_on is not None or supplies_percent is not None or supplies_cap is not None or supplies_no_cap:
        value, n = _supplies_change(supplies_on, supplies_percent, supplies_cap, supplies_no_cap)
        if n:
            planned.append((shop_supplies.SETTING, value))
            notes += n
    if booking_prices:
        value, n = _booking_change(booking_prices)
        if n:
            planned.append(("booking_services", value))
            notes += n
    for key, value in planned:
        business_settings.save(db, key, value, actor)
    return notes
