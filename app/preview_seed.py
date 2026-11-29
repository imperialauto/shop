"""Made-up records for a disposable preview. Runs only in preview mode, and only on an empty database."""
import os
import secrets
from datetime import datetime, timedelta

from app.appointment_model import Appointment, BookingSlot  # noqa: F401
from app.appointments import PHOENIX
from app.auth import hash_password, verify_password
from app.database import Base, SessionLocal, engine
from app.dispatch_model import DispatchAudit  # noqa: F401
from app.models import Customer, LineItem, RepairOrder, User, Vehicle
from app.public_site import preview_mode, preview_open
from app.security import UserMfa  # noqa: F401

SLOT_HOURS = {5: (12, 14, 15), **{day: (11, 13, 15, 17) for day in range(5)}}


def add_missing_columns() -> list[str]:
    """Preview only: an older disposable preview database gets new nullable columns, so the preview can run
    current code. Never runs outside preview mode; production uses reviewed migrations."""
    if not preview_mode():
        return []
    from sqlalchemy import inspect, text
    added = []
    with engine.begin() as conn:
        schema = inspect(conn)
        existing = set(schema.get_table_names())
        for name, table in Base.metadata.tables.items():
            if name not in existing:
                continue
            have = {c["name"] for c in schema.get_columns(name)}
            for column in table.columns:
                if column.name in have or not column.nullable or column.primary_key:
                    continue
                kind = column.type.compile(dialect=conn.dialect)
                conn.execute(text(f'ALTER TABLE "{name}" ADD COLUMN IF NOT EXISTS "{column.name}" {kind}'))
                added.append(f"{name}.{column.name}")
    return added


def seed_costs(text: str | None = None) -> int:
    """Preview only: loads recurring costs pasted into PREVIEW_COSTS (one cost a line, the Costs page's paste
    format) when the preview has none yet. Keeps real figures out of the code: they live in the preview's
    settings. Returns how many were added."""
    if not preview_mode():
        return 0
    text = os.getenv("PREVIEW_COSTS", "") if text is None else text
    if not text.strip():
        return 0
    from app.cost_model import RecurringCost
    from app.cost_plan import parse_paste
    from app.routes.costs import _add_entry
    added = 0
    with SessionLocal() as db:
        if db.query(RecurringCost).count():
            return 0
        entries, _problems = parse_paste(text.replace("\\n", "\n"), datetime.now(PHOENIX).date())
        for entry in entries:
            added += 1 if _add_entry(db, entry, "preview-seed")[0] else 0
        db.commit()
    return added


def seed() -> bool:
    password = os.getenv("PREVIEW_OWNER_PASSWORD", "")
    if preview_open() and len(password) < 12:
        password = ""  # an open test copy signs in with one tap; the owner gets a random password nobody sees
    elif not preview_mode() or len(password) < 12:
        return False
    from app import business_settings, cost_model, lead_model  # noqa: F401  register every table for the preview
    Base.metadata.create_all(engine)
    add_missing_columns()
    seed_costs()
    with SessionLocal() as db:
        owner = db.query(User).filter(User.username == "preview-owner").first()
        if owner is not None:  # lets a test password be replaced without rebuilding the data
            if password and not verify_password(password, owner.password_hash or ""):
                owner.password_hash = hash_password(password)  # only a changed password; re-hashing would sign everyone out
                db.commit()
            return False
        db.add(User(username="preview-owner", full_name="Preview Owner", role="owner",
                    password_hash=hash_password(password or secrets.token_urlsafe(32))))
        for n, (first, last) in enumerate([("Pat", "Sample"), ("Lee", "Testcase"), ("Sam", "Example")], 1):
            customer = Customer(first_name=first, last_name=last, phone=f"(602) 555-010{n}", email=f"{first.lower()}@example.com")
            db.add(customer)
            db.flush()
            vehicle = Vehicle(customer_id=customer.id, year=2015 + n, make="Ford", model="Fusion", vin=f"TESTVIN000000000{n}", mileage=90000 + n)
            db.add(vehicle)
            db.flush()
            order = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status="in_progress",
                                concern=f"Made-up preview job {n}.", public_token=secrets.token_urlsafe(32))
            db.add(order)
            db.flush()
            db.add(LineItem(repair_order_id=order.id, description="Sample labor", item_type="labor", quantity=1, unit_price=0))
        today = datetime.now(PHOENIX).replace(minute=0, second=0, microsecond=0)
        for offset in range(1, 15):
            day = today + timedelta(days=offset)
            for hour in SLOT_HOURS.get(day.weekday(), ()):
                start = day.replace(hour=hour)
                db.add(BookingSlot(resource_id="bay-1", starts_at=start, ends_at=start + timedelta(hours=1)))
        db.commit()
    return True


def seed_test_shop() -> bool:
    """Preview only, with shops on: a second, made-up mobile shop with its own owner login and customer,
    so a test copy can check that one shop never sees another's records. Its password is random and
    never shown; on an open test copy it signs in with the one-tap test login."""
    if not preview_mode() or os.getenv("MULTI_SHOP_ENABLED", "").lower() != "true":
        return False
    from app.shop_model import Shop
    from app.tenancy import all_shops, use_shop
    with SessionLocal() as db, all_shops():
        if db.query(Shop).filter(Shop.slug == "test-mobile").first() is not None:
            return False
        if db.query(User).filter(User.username == "test-mobile-owner").first() is not None:
            return False
        shop = Shop(slug="test-mobile", name="Test Mobile Mechanic", kind="mobile", is_test=True, track_arrivals=True)
        db.add(shop)
        db.flush()
        shop_id = shop.id
        db.commit()
    with SessionLocal() as db, use_shop(shop_id):
        db.add(User(username="test-mobile-owner", full_name="Test Mobile Owner", role="owner", is_active=True,
                    password_hash=hash_password(secrets.token_urlsafe(32)), shop_id=shop_id))
        customer = Customer(first_name="Rory", last_name="Mobiletest", phone="(602) 555-0199", email="rory@example.com", shop_id=shop_id)
        db.add(customer)
        db.flush()
        db.add(Vehicle(customer_id=customer.id, year=2012, make="Honda", model="Civic", vin="TESTVINMOBILE0001", mileage=120000, shop_id=shop_id))
        db.commit()
    return True
