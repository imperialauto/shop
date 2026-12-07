"""Public website content and input rules for the replacement imperialautophx.com.

Pure data and validation only: no database access, no network calls and no
customer messages. Everything the public pages say about the business lives
here so the owner can review it in one place before cutover.
"""
import json
import os
import re
from dataclasses import dataclass, field, replace
from datetime import time as dt_time

from app import business_settings

PRODUCTION_PROJECT_ID = "97a71288-74a7-4405-9789-b74fda7b8939"

# Suite confirmed by the owner on 2026-11-05. Phone, email and hours match the owner's records.
BUSINESS = {
    "name": "Imperial Auto Care",
    "legal_name": "Imperial Auto Care LLC",
    "phone_display": "(480) 914-4144",
    "phone_tel": "+14809144144",
    "email": "jaelan@imperialautocarellc.com",
    "street": "7915 N Glen Harbor Blvd, Suite 508",
    "city": "Glendale",
    "region": "AZ",
    "postal": "85307",
    "hours": [
        ("Monday – Friday", "11 AM – 7 PM"),
        ("Saturday", "12 PM – 5 PM"),
        ("Sunday", "Shop closed"),
        ("Roadside and mobile diesel", "24 hours, 7 days"),
    ],
    "area": "Glendale, Arizona",
    "imperial": True,
    "site_home": "/site/",
    "time_label": "Arizona time",
}


def business() -> dict:
    """Imperial's details, or another shop's own when its public site is open (multi-shop)."""
    from app import shop_settings
    shop_id = shop_settings.other_shop_id()
    return BUSINESS if shop_id is None else shop_settings.business(shop_id)


def business_for(shop_id: int | None) -> dict:
    """The details of the shop a record belongs to. A customer's private link (status, signing) has no
    signed-in shop, so the job's own shop decides whose name and phone the customer sees."""
    from app import shop_settings, tenancy
    if not tenancy.enabled() or not shop_id or shop_id == tenancy.DEFAULT_SHOP_ID:
        return BUSINESS
    return shop_settings.business(shop_id)


# Google rating and reviews, copied word for word from the Google Business listing on 2026-11-30.
# Owner asked for three quoted reviews plus the star rating with a link (Nov 30, 2026).
GOOGLE_RATING = {"stars": "4.8", "count": 49,
                 "url": "https://www.google.com/maps/search/?api=1&query=Imperial+Auto+Care+7915+N+Glen+Harbor+Blvd+Glendale+AZ"}
REVIEWS = (
    ("Trey J.", "10/10 couldn’t recommend a better shop. Went to the shop thinking I needed my compressor replaced "
                "( compressor was fine) but Jay quickly assessed the issue and sent me on my way with ice cold A/C."),
    ("Jennifer B.", "Great and friendly service he came and picked up my key for me then went and got my car for me "
                    "when I was having a hard time and great prices also so get at them."),
    ("Hector G.", "Great dude! Has got me back on the road twice now! Great service definitely recommend."),
)


@dataclass(frozen=True)
class ServiceLine:
    slug: str
    name: str
    short: str
    intro: str
    points: tuple[str, ...]
    note: str = ""
    division: str = "Imperial Auto Care"
    # Owner-approved price list shown on the page: column headings and (name, description, prices) rows.
    price_columns: tuple[str, ...] = ()
    price_rows: tuple[tuple[str, str, tuple[str, ...]], ...] = ()


SERVICE_LINES: tuple[ServiceLine, ...] = (
    ServiceLine(
        "auto-repair", "Auto repair and diagnostics",
        "Check engine lights, drivability, electrical and everyday repairs on gas cars, trucks and SUVs.",
        "Bring it to the shop and we find the cause before we replace parts. You get a written estimate before work starts.",
        ("Check engine light and drivability diagnostics", "Electrical and wiring faults",
         "Brakes, steering and suspension", "Cooling system, A/C and heating", "Maintenance and inspections"),
    ),
    ServiceLine(
        "diesel", "Diesel repair",
        "Powerstroke, Cummins and Duramax pickups, including the jobs other shops send away.",
        "We take on diesel work that other shops turn down, from fuel system faults to no-starts.",
        ("6.0L and 6.7L Powerstroke", "Cummins", "Duramax", "Fuel system and injection diagnostics",
         "Cooling, electrical and starting problems"),
    ),
    ServiceLine(
        "european-sprinter", "European and Sprinter",
        "Mercedes Sprinter vans and European vehicles, diagnosed with the right tools.",
        "Sprinter vans and European vehicles get the same diagnose-first approach, with an estimate before any work.",
        ("Mercedes-Benz Sprinter, gas and diesel", "BMW and Mercedes-Benz", "Module and network diagnostics",
         "Cooling, turbo and fuel system repairs"),
    ),
    ServiceLine(
        "dps6-transmission", "Ford DPS6 PowerShift",
        "Clutch and shudder repairs for the Focus and Fiesta dual-clutch transmission.",
        "DPS6 work is done in the shop and starts with a diagnostic so we quote the right repair.",
        ("Shudder, slipping and hesitation diagnosis", "Clutch replacement", "Shop-only repair"),
        note="A diagnostic comes first on every DPS6 job.",
    ),
    ServiceLine(
        "heavy-duty", "Heavy-duty diesel trucks",
        "Semis, 18-wheelers, box trucks and medium-duty diesel work trucks. Roadside help 24/7.",
        "We repair heavy-duty and medium-duty diesel trucks, at the shop or where the truck broke down. "
        "Broken down at night? Roadside service runs 24/7.",
        ("18-wheelers and Class 8 semis", "Box trucks and medium-duty work trucks",
         "No-start, charging and starting systems", "Fuel, cooling and air system repairs",
         "Electrical and module diagnostics"),
        note="Large trucks are often repaired on site. Tell us where the truck is when you send a request.",
    ),
    ServiceLine(
        "fleet", "Fleet service",
        "Maintenance and repairs for company trucks, vans and fleet vehicles of every size.",
        "Keep vehicles earning. We work with fleet owners on scheduled service, inspections, repairs and roadside calls.",
        ("Fleet maintenance and inspections", "Pickups, vans, box trucks and semis", "Rental and car-share fleet vehicles",
         "Roadside and no-start calls for fleet units", "One account for every vehicle"),
    ),
    ServiceLine(
        "mobile-roadside", "Mobile no-start and roadside",
        "24/7 18-wheeler jump starts, no-start calls and on-site repairs when a vehicle can't come to us.",
        "Stuck with a truck or car that won't start? We come to you for jump starts, no-start diagnosis and on-site repairs. "
        "Open 24 hours, 7 days a week, including nights, weekends and holidays.",
        ("18-wheeler and semi jump starts", "No-start diagnosis at your location",
         "Batteries, starters, alternators and belts", "Air system and charging problems",
         "Cars, pickups, work trucks and Class 8 semis"),
        note="Roadside work is quoted when we confirm the call. Mobile service calls are $75 to $150 for cars, based on distance, "
             "and $175 and up for diesel. They aren't taken off the repair. After shop hours: a $350 call-out fee, then $262.50 an hour "
             "($300 an hour on holidays). We serve Phoenix, Glendale and beyond; longer trips are quoted by mileage. Send a roadside request online, or call for emergencies.",
    ),
    ServiceLine(
        "towing", "Towing and roadside dispatch",
        "Towing is available through Imperial Auto Care. Send the location and we will confirm your request.",
        "Broken down or need a vehicle moved? Roadside dispatch runs 24/7. Send the location and vehicle details. "
        "If you are in danger, call 911 first.",
        ("Towing requests", "Roadside help requests", "Vehicle bring-ins for repairs"),
        note="Towing is $95 plus $4 a mile. Dispatch requests need staff confirmation. Nothing is dispatched until we confirm it with you.",
    ),
    ServiceLine(
        "rentals", "Vehicle rentals",
        "Rental vehicles for gig drivers. Ask about current availability.",
        "We rent vehicles to gig drivers. Send a request and we will go over current vehicles, rates and requirements.",
        ("Rentals for gig drivers", "Current availability by request"),
        note="Rental rates are shared when you ask, not published here yet.",
    ),
    # Imperial Auto Customs (public name; NVZN stays off the website, owner's call Nov 2026).
    # Tint and wraps are quote-only until the owner sets a pricing matrix (Nov 27, 2026).
    ServiceLine(
        "window-tint-wraps", "Window tint and wraps",
        "Window tint and vinyl wraps, quoted for your vehicle.",
        "Cut heat and glare and protect your interior from the Arizona sun, or change your vehicle's look. "
        "Tint and wraps are quoted for your vehicle before any work starts.",
        ("Front side windows", "Rear side windows and back glass", "Windshield visor strip",
         "Old tint removal", "Full and partial vinyl wraps"),
        note="Tell us the year, make and model, which windows or panels you want done, and whether there's old tint or vinyl to remove.",
        division="Imperial Auto Customs",
    ),
    ServiceLine(
        "detailing", "Auto detailing",
        "Interior and exterior detailing, from daily drivers to work trucks.",
        "We bring the inside and outside back to clean, and take our time on the parts most places rush: "
        "door jambs, vents, seats, carpet and trim.",
        ("Exterior detail: hand wash, wheels and tires, trim dressing, sealant",
         "Interior detail: vacuum, shampoo, seats, dash, vents and glass",
         "Full detail, inside and out", "Add a detail while your vehicle is here for repairs"),
        note="Detailing is quoted by vehicle size and condition. Pet hair, heavy stains and work-truck interiors may add time.",
        division="Imperial Auto Customs",
    ),
    # Prices approved by the owner on 2026-11-27. Multi-stage restoration and 7-year ceramic are not
    # approved for the website yet, so they are quoted after we see the vehicle.
    ServiceLine(
        "paint-correction-ceramic", "Paint correction and ceramic coating",
        "Remove swirls and light scratches, then lock in the gloss.",
        "Paint correction is machine polishing that removes swirl marks, haze and light scratches from your clear coat. "
        "A ceramic coating goes on after, so the paint stays glossy, sheds water and dirt, and washes clean faster.",
        ("Paint inspection before any work starts", "1-step and 2-step machine correction",
         "2-year and 5-year ceramic coatings", "Full decontamination wash with every ceramic coating"),
        note="We look at your paint first and confirm which level it needs before work starts. "
             "Heavily neglected paint and longer-term coatings are quoted after we see the vehicle.",
        division="Imperial Auto Customs",
        price_columns=("Car or coupe", "SUV or half-ton", "Full-size, HD or van"),
        price_rows=(
            ("1-step correction", "Removes light swirls and haze, with a sealant finish.", ("$349", "$449", "$549")),
            ("2-step correction", "For heavier swirls and scratches.", ("$649", "$799", "$949")),
            ("Shield ceramic, 2-year", "Includes a full decontamination wash and a 1-step enhancement polish.",
             ("$699", "$849", "$999")),
            ("Armor ceramic, 5-year", "Includes a full decontamination wash and a 1-step enhancement polish.",
             ("$1,099", "$1,299", "$1,499")),
        ),
    ),
)

SERVICE_LINE_BY_SLUG = {line.slug: line for line in SERVICE_LINES}

# The main online action for each service line. Phone stays available, but never as the main path,
# except as the emergency option on roadside and towing.
ROADSIDE_LINES = {"towing", "mobile-roadside"}
CUSTOMS_LINES = {"window-tint-wraps", "detailing", "paint-correction-ceramic"}


def hidden_slugs() -> set[str]:
    """Services the owner hid in the Security & Privacy Center (rentals by default)."""
    try:
        from app import security_controls
        return set(security_controls.value("hidden_services"))
    except Exception:
        return {"rentals"}


def visible_lines() -> tuple[ServiceLine, ...]:
    hidden = hidden_slugs()
    return tuple(line for line in SERVICE_LINES if line.slug not in hidden)


def line_actions(slug: str) -> list[tuple[str, str]]:
    """[(label, href)], main action first."""
    estimate = ("Request an estimate", f"/site/estimate?service={slug}")
    if slug in ROADSIDE_LINES:
        return [("Request roadside help", "/site/roadside"), estimate]
    if slug == "auto-repair":
        return [("Book a diagnostic", "/site/book?service=diagnostic"), estimate]
    if slug == "heavy-duty":
        return [("Request roadside help", "/site/roadside"), estimate]
    if slug in ("diesel", "european-sprinter", "dps6-transmission", "fleet"):
        return [estimate, ("Book a diagnostic", "/site/book?service=diagnostic")]
    if slug in CUSTOMS_LINES:
        return [("Request a quote", f"/site/estimate?service={slug}")]
    return [("Request online", f"/site/estimate?service={slug}")]


@dataclass(frozen=True)
class BookableService:
    """A standard service a customer may book online without talking to us first."""
    slug: str
    name: str
    description: str
    minutes: int
    price: float | None = None
    price_type: str = "exact"  # "exact" for predictable work, "starting" for variable work
    mobile: bool = False
    # Vehicle-class starting prices for a package (e.g. brakes): {"sedan": 349, ...}. Never a final price.
    tiers: tuple = ()
    per: str = ""  # unit the price covers, e.g. "axle"
    # A special stays off the site until the owner saves its price. It is never "price on request".
    needs_price: bool = False
    # Price when done at the customer's location, before the ZIP's mobile fee. None: same as the shop price.
    mobile_price: float | None = None

    @property
    def price_label(self) -> str:
        if self.price is None:
            return "Price coming soon"
        if self.price == 0 and self.price_type == "exact" and not self.per:
            if self.mobile and self.mobile_price:
                return f"Free at the shop, ${self.mobile_price:,.2f} at your location".replace(".00 ", " ")
            return "Free"
        amount = f"${self.price:,.2f}".removesuffix(".00")
        label = f"From {amount}" if self.price_type == "starting" else amount
        return f"{label} per {self.per}" if self.per else label

    def tier(self, key: str):
        return next((t for t in self.tiers if t[0] == key), None)


# Price of each quart over the 5 in the oil change special (owner, Dec 7 2026: $14.99; was $10.99).
# Shown on the booking card and on the job's oil change line. The 5 quarts inside the special stay
# at the package split in estimate_prefill.OIL_QUART_PRICE.
EXTRA_OIL_QUART_PRICE = 14.99

# Owner approved these six on 2026-11-05, subject to final prices and times.
# Final values come from PUBLIC_SERVICE_CATALOG. No price is ever assumed here.
BOOKABLE_SERVICES: tuple[BookableService, ...] = (
    BookableService("diagnostic", "Basic in-shop diagnostic screening", "Initial screening for warning lights, noises or drivability concerns. Advanced diagnostic testing requires a separate estimate and your approval.", 60),
    BookableService("brake-inspection", "Brake inspection", "Pads, rotors, fluid and hardware checked, with an estimate if anything needs work.", 60),
    BookableService("ac-check", "A/C performance check", "We check how the A/C is cooling and look for leaks.", 60),
    BookableService("battery-charging", "Battery and charging test", "Battery, starter and alternator tested.", 30),
    BookableService("pre-purchase", "Pre-purchase inspection", "A full look over a vehicle before you buy it.", 90),
    # Package with vehicle-class starting prices. Parts fitment, labor time and margin are checked
    # by the shop before the price is final, so it is always shown as a starting price.
    BookableService("brake-pads-rotors", "Brake pads and rotors", "New pads and rotors on one axle. The final price is confirmed after we check parts for your exact vehicle.", 120,
                    price_type="starting", per="axle"),
    # Owner asked for this special on 2026-11-22 (full synthetic, up to 5 qt, filter, inspection).
    # Hidden until its price is saved in Settings, so the site never shows it unpriced.
    BookableService("oil-change", "Full synthetic oil change", "Up to 5 quarts of full synthetic oil, a new oil filter and a free multi-point inspection. "
                    f"Plus tax on parts. Extra quarts are ${EXTRA_OIL_QUART_PRICE:.2f} each; a special filter is quoted before we start.", 30, needs_price=True),
)

VEHICLE_CLASSES = {"sedan": "Sedan or compact", "suv": "SUV or crossover", "pickup": "Pickup or large SUV"}


def preview_mode() -> bool:
    """A disposable preview may test unpriced booking. It never works in production."""
    return (os.getenv("PUBLIC_PREVIEW_MODE", "").lower() == "true"
            and os.getenv("RAILWAY_ENVIRONMENT_NAME", "").lower() != "production"
            and os.getenv("RAILWAY_PROJECT_ID") != PRODUCTION_PROJECT_ID)


def preview_code() -> str:
    return "" if preview_open() else (os.getenv("PREVIEW_ACCESS_CODE", "") if preview_mode() else "")


def preview_open() -> bool:
    """A test copy with made-up data that anyone with its link may open, with no code and no password:
    the sign-in page lists its test logins as buttons. Owner, Nov 29 2026: test copies should never need
    him to type anything. Only ever in preview mode, so never in production."""
    return preview_mode() and os.getenv("PREVIEW_OPEN_ACCESS", "").lower() == "true"


def booking_closed_days() -> set[int]:
    """Weekdays closed to online booking, 0 is Monday. Shop hours already close Sunday."""
    raw = business_settings.raw("booking_closed_days") or ""
    return {int(day) for day in raw.split(",") if day.strip().isdigit()}


def service_catalog() -> dict[str, dict]:
    """PUBLIC_SERVICE_CATALOG: {"diagnostic": {"price": 0, "price_type": "exact", "minutes": 60, "mobile": false}}"""
    try:
        data = json.loads(business_settings.raw("booking_services") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# Quick jobs that may be booked at the customer's location. Anything needing heavy lifting or the A/C
# machine (A/C check, pre-purchase on a lift) stays at the shop, whatever the catalog says.
MOBILE_OK_SERVICES = frozenset({"diagnostic", "brake-inspection", "brake-pads-rotors", "battery-charging"})

# Owner, Nov 28 2026: the battery test is free at the shop; at the customer's location it is $37.50,
# plus the ZIP's mobile fee. Used only while the shop price is $0; a catalog "mobile_price" overrides it.
MOBILE_PRICE_DEFAULTS = {"battery-charging": 37.50}


def _with_catalog(service: BookableService, entry: dict) -> BookableService:
    try:
        price = None if entry.get("price") is None else float(entry["price"])
        minutes = int(entry.get("minutes", service.minutes))
    except (TypeError, ValueError):
        return service
    if (price is not None and price < 0) or not 15 <= minutes <= 480:
        return service
    try:
        default = MOBILE_PRICE_DEFAULTS.get(service.slug) if price == 0 else None  # only while the shop visit is free
        mobile_price = entry.get("mobile_price", default)
        mobile_price = None if mobile_price is None else round(float(mobile_price), 2)
    except (TypeError, ValueError):
        mobile_price = None
    if mobile_price is not None and not 0 <= mobile_price <= 100000:
        mobile_price = None
    kind = "starting" if entry.get("price_type") == "starting" or service.tiers or entry.get("tiers") else "exact"
    tiers = ()
    if isinstance(entry.get("tiers"), dict):
        try:
            saved = entry["tiers"]  # shown smallest vehicle first, whatever order the settings were saved in
            tiers = tuple((k, VEHICLE_CLASSES[k], float(saved[k])) for k in VEHICLE_CLASSES if k in saved and float(saved[k]) >= 0)
        except (TypeError, ValueError):
            tiers = ()
        if tiers and price is None:
            price = min(t[2] for t in tiers)
        kind = "starting"
    mobile = entry.get("mobile") is True and service.slug in MOBILE_OK_SERVICES
    from app import shop_settings
    if service.slug == "oil-change" and shop_settings.other_shop_id() is not None:  # $10.99 a quart is Imperial's price
        service = replace(service, description=service.description.split(" Plus tax on parts.")[0] + " Plus tax on parts.")
    return replace(service, price=price, minutes=minutes, price_type=kind, mobile=mobile, tiers=tiers,
                   mobile_price=mobile_price if mobile and not tiers else None)


def approved_bookable_services() -> list[BookableService]:
    """PUBLIC_BOOKING_SERVICES is a comma list of slugs. Unset means all approved services."""
    catalog = service_catalog()
    raw = os.getenv("PUBLIC_BOOKING_SERVICES")
    wanted = None if raw is None else {part.strip() for part in raw.split(",") if part.strip()}
    services = [_with_catalog(s, catalog.get(s.slug) or {}) for s in BOOKABLE_SERVICES if wanted is None or s.slug in wanted]
    return [s for s in services if not (s.needs_price and s.price is None)]


def _unpriced_preview() -> bool:
    """A disposable preview with no prices at all may book unpriced services to test the flow.
    Once any price is configured, the preview behaves exactly like production."""
    return preview_mode() and not any(isinstance(e, dict) and (e.get("price") is not None or e.get("tiers"))
                                      for e in service_catalog().values())


def bookable_services() -> list[BookableService]:
    """Only services with a price can be booked, except in an unpriced disposable preview."""
    return [s for s in approved_bookable_services() if s.price is not None or _unpriced_preview()]


def bookable_service(slug: str) -> BookableService | None:
    return next((s for s in bookable_services() if s.slug == slug), None)


def requestable_services() -> list[BookableService]:
    """Approved standard services without a final price yet. They are requested online, not booked,
    so the customer is never sent to the phone just because a price isn't set."""
    return [s for s in approved_bookable_services() if s.price is None and not _unpriced_preview()]


def auto_times() -> dict:
    """PUBLIC_AUTO_TIMES: {"resources": ["bay-1"], "step_minutes": 30}. Offers open times straight from
    shop hours, so nobody has to publish slots by hand. Empty means only published slots are offered."""
    try:
        data = json.loads(business_settings.raw("booking_auto_times") or "{}")
        resources = [str(r).strip()[:80] for r in data.get("resources", []) if str(r).strip()]
        step = int(data.get("step_minutes", 30))
    except (ValueError, TypeError, AttributeError):
        return {}
    if not resources or step not in (15, 20, 30, 60):
        return {}
    return {"resources": resources[:4], "step_minutes": step}


@dataclass(frozen=True)
class MobileRules:
    admin_minutes: int = 30   # paperwork, cleanup and loading the truck, after the drive back
    daily_limit: int = 2      # online mobile visits a day (every mobile visit on the calendar counts)
    last_start: dt_time = dt_time(15, 0)
    needs_approval: bool = True  # online mobile bookings wait for the owner's Confirm


# "How did you find us?" on online bookings, so the owner can see which ads and listings bring work in.
FOUND_US_OPTIONS = ("Google search", "Google Maps", "Facebook or Instagram", "TikTok", "Yelp", "Apple Maps",
                    "Friend or family", "Drove by", "Returning customer", "Other")


def found_us(choice, utm_source=None) -> str:
    """The customer's answer, or the ad tag on the link they came from. Anything else is dropped."""
    picked = next((o for o in FOUND_US_OPTIONS if o == (choice or "").strip()), "")
    tag = "".join(c for c in (utm_source or "").strip().lower() if c.isalnum() or c in "-_.")[:40]
    return "; ".join(p for p in (picked, f"link tag {tag}" if tag else "") if p)


def referred_by(value) -> str:
    """Name or phone number of the person who sent the customer, one line, 80 characters at most."""
    text = " ".join(str(value or "").replace("<", " ").replace(">", " ").split())
    return text[:80].strip()


def mobile_rules() -> MobileRules:
    """PUBLIC_MOBILE_RULES: {"admin_minutes": 30, "daily_limit": 2, "last_start": "15:00", "needs_approval": true}.
    Missing or bad values fall back to these defaults, never to looser ones."""
    default = MobileRules()
    try:
        data = json.loads(business_settings.raw("mobile_booking_rules") or "{}")
        if not isinstance(data, dict):
            return default
    except ValueError:
        return default
    rules = {}
    try:
        if 0 <= int(data.get("admin_minutes", default.admin_minutes)) <= 120:
            rules["admin_minutes"] = int(data.get("admin_minutes", default.admin_minutes))
        if 0 <= int(data.get("daily_limit", default.daily_limit)) <= 10:
            rules["daily_limit"] = int(data.get("daily_limit", default.daily_limit))
    except (TypeError, ValueError):
        pass
    try:
        hour, minute = str(data.get("last_start", "15:00")).split(":")
        rules["last_start"] = dt_time(int(hour), int(minute))
    except (TypeError, ValueError):
        pass
    if data.get("needs_approval") is False:
        rules["needs_approval"] = False
    return replace(default, **rules)


@dataclass(frozen=True)
class MobileZone:
    fee: float | None  # None only in a preview, where no fee has been verified
    travel_minutes: int


DIESEL_SERVICE_CALL = 175.0  # Owner's diesel rate, Nov 30, 2026: diesel visits use this instead of the distance fee


def diesel_zone(zone: MobileZone | None, diesel: bool) -> MobileZone | None:
    """A diesel visit keeps the ZIP code's travel time but pays the diesel service call, not the distance fee."""
    return MobileZone(DIESEL_SERVICE_CALL, zone.travel_minutes) if zone is not None and diesel else zone


def mobile_zone(zip_code: str | None) -> MobileZone | None:
    """PUBLIC_MOBILE_ZONES: {"85000": {"fee": 0, "travel_minutes": 30}}. Unlisted ZIP codes are not served online."""
    try:
        zones = json.loads(business_settings.raw("mobile_zones") or "{}")
        entry = zones.get((zip_code or "").strip())
        if not isinstance(entry, dict):
            return None
        fee = None if entry.get("fee") is None and preview_mode() else float(entry["fee"])
        travel = int(entry["travel_minutes"])
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    return MobileZone(fee, travel) if (fee is None or fee >= 0) and 0 <= travel <= 240 else None


def forms_enabled(read_only: bool) -> bool:
    """Public forms only write when the app is writable and the owner switched them on."""
    return not read_only and os.getenv("PUBLIC_FORMS_ENABLED", "").strip().lower() == "true"


def indexable() -> bool:
    """Search engines stay out until cutover so the live Squarespace site keeps its ranking."""
    return os.getenv("PUBLIC_SITE_INDEXABLE", "").strip().lower() == "true"


# ── Input rules ──────────────────────────────────────────────────────────────
VIN_PATTERN = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
NAME_LIMIT = 64
TEXT_LIMIT = 2000


class FormError(ValueError):
    pass


def clean_text(value: str | None, limit: int) -> str:
    text = " ".join((value or "").split()) if limit <= 128 else (value or "").strip()
    return text[:limit]


def normalize_phone(value: str | None) -> str:
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10 or digits[0] in "01":
        raise FormError("Enter a 10-digit US phone number.")
    return digits


def phone_digits(value: str | None) -> str:
    """Comparable digits for an already stored phone. Never raises."""
    digits = re.sub(r"\D", "", value or "")
    return digits[1:] if len(digits) == 11 and digits.startswith("1") else digits


def format_phone(digits: str) -> str:
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"


def normalize_vin(value: str | None) -> str:
    vin = re.sub(r"[\s-]", "", value or "").upper()
    if not vin:
        return ""
    if not VIN_PATTERN.match(vin):
        raise FormError("A VIN is 17 letters and numbers and never uses I, O or Q. Leave it blank if you are not sure.")
    return vin


def normalize_email(value: str | None) -> str:
    email = (value or "").strip()
    if not email:
        return ""
    if len(email) > 128 or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise FormError("Check the email address.")
    return email


def normalize_year(value: str | None, this_year: int) -> int | None:
    text = (value or "").strip()
    if not text:
        return None
    if not text.isdigit() or not 1950 <= int(text) <= this_year + 1:
        raise FormError("Check the vehicle year.")
    return int(text)


def normalize_mileage(value: str | None) -> int | None:
    text = re.sub(r"[,\s]", "", value or "")
    if not text:
        return None
    if not text.isdigit() or int(text) > 2_000_000:
        raise FormError("Check the mileage.")
    return int(text)


@dataclass
class SubmissionLimiter:
    """Caps public form submissions per address. In memory, like the login limiter."""
    limit: int = field(default_factory=lambda: int(os.getenv("PUBLIC_FORM_HOURLY_LIMIT") or 5))
    window_seconds: int = 3600
    seen: dict[str, list[float]] = field(default_factory=dict)

    control: str = ""  # Security & Privacy Center setting that overrides the limit

    def current_limit(self) -> int:
        if self.control:
            try:
                from app import security_controls
                return security_controls.value(self.control)
            except Exception:
                pass
        return self.limit

    def allow(self, key: str, now: float) -> bool:
        recent = [t for t in self.seen.get(key, []) if now - t < self.window_seconds]
        if len(recent) >= self.current_limit():
            self.seen[key] = recent
            return False
        recent.append(now)
        self.seen[key] = recent
        return True
