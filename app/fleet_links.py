"""Fleet customers on their customer link: every vehicle they have with us, each vehicle's past visits, and a
Book service button per vehicle.

A fleet customer is one the shop marked Fleet on the customer page (customer_type "fleet"). The section sits on
the job's existing customer link (/status/<token>), so any link the owner already has shows the whole fleet. The
office can turn it off per job with the "All their vehicles and booking" switch on the Customer link card (for
a link that went to a driver instead of the owner). U-Haul is left out: U-Haul sends work through its vendor
portal, not this page.

Nothing here texts or emails anyone. Booking goes through the website's booking page with the fleet's link
(app/routes/public_site.py), so the visit lands on this customer and the vehicle they picked.
"""
from datetime import timezone

from app import approval_jobs, customer_links, shop_supplies

MAX_VEHICLES = 60
MAX_VISITS = 25
MAX_WORK_ROWS = 6
HIDDEN_STATUSES = ("cancelled",)


def is_fleet(customer) -> bool:
    if customer is None or getattr(customer, "customer_type", None) != "fleet":
        return False
    return not (getattr(customer, "fleet_name", None) or "").strip().lower().startswith("u-haul")


def fleet_label(customer) -> str:
    name = (getattr(customer, "fleet_name", None) or "").strip()
    if name:
        return name
    # A record still named "Unknown (4220)" shows no name rather than the placeholder (found Dec 8 on job 34).
    from app.name_finder import placeholder
    parts = ((customer.first_name or "").strip(), (customer.last_name or "").strip())
    return " ".join(p for p in parts if p and not placeholder(p))


def shows(db, ro, link_settings: dict | None = None) -> bool:
    """True when this job's link shows the fleet section: a fleet customer and the switch left on."""
    if not is_fleet(getattr(ro, "customer", None)):
        return False
    link_settings = link_settings or customer_links.settings(db, ro.id)
    return bool(link_settings["shows"].get("fleet", True))


def work_done(ro, bill: dict) -> list[str]:
    """What the visit was, in the customer's words: each estimate job's name once, then loose parts and labor.
    Shop-only notes, supplies, discounts and declined lines are left out."""
    rows = []
    for block in bill["sections"]:
        if block["job"] and block["job"] != "Other work":
            rows.append(block["job"])
            continue
        for li in block["lines"]:
            if li.approval == "declined" or (li.item_type or "") in ("discount", "misc", "tax"):
                continue
            if customer_links.shop_only(li) or shop_supplies.is_auto(li):
                continue
            name = customer_links.display_name(li)
            if name and name not in rows:
                rows.append(name)
    return rows


def _when(ro):
    stamp = ro.created_at
    if stamp is None:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def visit(db, ro, current_id: int) -> dict:
    from app.appointments import PHOENIX
    from app.security_controls import link_expired
    bill = customer_links.bill(ro)
    work = work_done(ro, bill)
    when = _when(ro)
    has_price = bill["total"] > 0 or bill["paid"] > 0
    return {
        "id": ro.id,
        "current": ro.id == current_id,
        "date": f"{when.astimezone(PHOENIX):%b} {when.astimezone(PHOENIX).day}, {when.astimezone(PHOENIX):%Y}" if when else "",
        "status": customer_links.STATUS_WORDS.get(ro.status, (ro.status or "").replace("_", " ").title()),
        "work": work[:MAX_WORK_ROWS], "more": max(len(work) - MAX_WORK_ROWS, 0),
        "finished": bill["finished"], "has_price": has_price,
        "total": bill["total"], "paid": bill["paid"],
        # Only a finished visit is owed; an estimate's total isn't a balance yet.
        "balance": bill["balance"] if bill["finished"] and has_price else 0.0,
        "mileage": ro.mileage_out or ro.mileage_in,
        # Each visit's own private page, when it still opens. The page they're on isn't linked to itself.
        "url": f"/status/{ro.public_token}" if ro.public_token and ro.id != current_id and not link_expired(ro) else "",
    }


def view(db, ro) -> dict | None:
    """The fleet section for this job's link, or None when it doesn't show.
    {"name", "vehicles": [{"id", "label", "engine", "vin_end", "plate", "visits": [...], "balance", "current"}],
     "vehicle_count", "visit_count", "balance", "book_token"}. Vehicles with the newest visit first."""
    from app.models import RepairOrder, Vehicle
    if not shows(db, ro):
        return None
    customer = ro.customer
    vehicles = (db.query(Vehicle).filter(Vehicle.customer_id == customer.id).order_by(Vehicle.id).limit(MAX_VEHICLES).all())
    orders = (db.query(RepairOrder).filter(RepairOrder.customer_id == customer.id,
                                           ~RepairOrder.status.in_(HIDDEN_STATUSES))
              .order_by(RepairOrder.created_at.desc(), RepairOrder.id.desc()).all())
    by_vehicle: dict[int, list] = {}
    for order in orders:
        by_vehicle.setdefault(order.vehicle_id, []).append(order)
    cards = []
    for v in vehicles:
        jobs = by_vehicle.get(v.id, [])[:MAX_VISITS]
        visits = [visit(db, order, ro.id) for order in jobs]
        vin = (v.vin or "").strip()
        cards.append({
            "id": v.id, "label": v.label, "engine": v.engine_label,
            "vin_end": vin[-6:] if len(vin) >= 6 else "",
            "plate": (v.license_plate or "").strip(),
            "visits": visits, "current": v.id == ro.vehicle_id,
            "balance": round(sum(x["balance"] for x in visits), 2),
            "newest": jobs[0].created_at if jobs and jobs[0].created_at else None,
            "newest_id": jobs[0].id if jobs else 0,
        })
    # The vehicle on this visit first, then the most recently seen.
    cards.sort(key=lambda c: (not c["current"], -(c["newest_id"] or 0)))
    return {
        "name": fleet_label(customer),
        "vehicles": cards,
        "vehicle_count": len(cards),
        "visit_count": sum(len(c["visits"]) for c in cards),
        "balance": round(sum(c["balance"] for c in cards), 2),
        "book_token": ro.public_token,
    }


def booking_customer(db, token: str | None, vehicle_ref: str | None):
    """For the booking page: (customer, vehicle or None, token) when a fleet customer's link asks to book,
    else None. vehicle_ref is one of their vehicle ids, or "new" for a vehicle we haven't seen yet.
    A link that has expired, is turned off for fleet, or belongs to someone who isn't fleet gives None, so
    the page is the plain website booking."""
    from app.models import RepairOrder, Vehicle
    from app.security_controls import link_expired
    token = (token or "").strip()
    if not token or len(token) > 64:
        return None
    ro = db.query(RepairOrder).filter(RepairOrder.public_token == token).first()
    if ro is None or link_expired(ro) or not shows(db, ro):
        return None
    vehicle = None
    ref = (vehicle_ref or "").strip()
    if ref.isdigit():
        vehicle = db.get(Vehicle, int(ref))
        if vehicle is None or vehicle.customer_id != ro.customer_id:
            return None
    elif ref != "new":
        return None
    return {"customer": ro.customer, "vehicle": vehicle, "token": token, "vehicle_ref": ref,
            "name": fleet_label(ro.customer), "job_id": ro.id}
