"""Made-up records for a disposable preview. Runs only in preview mode, and only on an empty database."""
import os
import secrets
from datetime import datetime, timedelta

from app.appointment_model import Appointment, BookingSlot  # noqa: F401
from app.appointments import PHOENIX
from app.auth import hash_password
from app.database import Base, SessionLocal, engine
from app.dispatch_model import DispatchAudit  # noqa: F401
from app.models import Customer, LineItem, RepairOrder, User, Vehicle
from app.public_site import preview_mode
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
    if not preview_mode() or len(password) < 12:
        return False
    from app import business_settings, cost_model, lead_model, port_times, push_model  # noqa: F401  register every table for the preview
    Base.metadata.create_all(engine)
    add_missing_columns()
    seed_costs()
    with SessionLocal() as db:
        owner = db.query(User).filter(User.username == "preview-owner").first()
        if owner is not None:  # lets a test password be replaced without rebuilding the data
            owner.password_hash = hash_password(password)
            db.commit()
            seed_uhaul()
            seed_uhaul_mail()
            seed_mobile()
            return False
        db.add(User(username="preview-owner", full_name="Preview Owner", password_hash=hash_password(password), role="owner"))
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
    seed_uhaul()
    seed_uhaul_mail()
    seed_mobile()
    return True


_UHAUL_SAMPLES = (
    ("U-Haul Customer Pat Example needs roadside assistance!",
     "Can you help? Made-up preview offer, no link."),
    ("U-Haul Down Equipment RPO 478-00888BA",
     "RPO: 478-00888BA\nEstimated amount: $ 150\n\nNotes:\n\nAC blowing hot air\n\nEquipment Info\n"
     "Equipment #: 5108 DC 9999X\nYear/Make/Model: 2018 / Ford / E450\nVin: 1FDXE4FS5JDC99999 | Plate: ZZ11111\n"
     "Repair By: 12/19/2026\n\nLocation Info\nMADE-UP DEALER LLC\n100 N EXAMPLE AVE / PHOENIX, AZ. 85037\n\n"
     "Reason Down\n( A/C ) Made-up preview request, blows hot air.\nRepair Dispatch Contact Info\n"),
    ("U-Haul Repair Purchase Order 478-007777Z Needs Review",
     "This has been resent to you because of the following reason :\n\nMade-up preview: please bill out if done\n\n"
     "U-Haul Repair Purchase Order: 478-007777Z\nIssued On: 11/20/2026\nCause: Transmission Issues\n"
     "Remarks: FROM ROADSIDE - made-up preview\nHotLine Ref #: 3000001\nEquipment #: JH0000C\n"
     "VIN#: 1FDNF6CN2MDF99999\nYear: 2021\nMake: FRD\nPlate #: ZZ22222\n"),
)


def seed_uhaul() -> int:
    """Preview only, and only when the U-Haul page is switched on and has no requests yet: files a few made-up
    U-Haul emails through the normal intake, so the page can be tried. Nothing reaches U-Haul."""
    from app import uhaul
    if not preview_mode() or not uhaul.enabled():
        return 0
    now = datetime.now(PHOENIX)
    with SessionLocal() as db:
        if db.query(uhaul.UhaulRequest).count():
            return 0
        for n, (subject, body) in enumerate(_UHAUL_SAMPLES, 1):
            uhaul.receive(db, {"message_id": f"preview-{n}", "thread_id": f"preview-thread-{n}",
                               "from": "U-Haul <noreply@uhaul.com>", "subject": subject, "body": body,
                               "date": (now - timedelta(minutes=5 * (len(_UHAUL_SAMPLES) - n) + 2)).isoformat()})
        db.commit()
    return len(_UHAUL_SAMPLES)


PREVIEW_MAILBOX = "preview-shop@example.com"


def _raw_mail(mid: str, sender: str, subject: str, text: str, when: datetime, labels=("INBOX",)) -> dict:
    """A Gmail-shaped message, made up, for the preview inbox. Nothing is fetched from or sent to Gmail."""
    import base64
    data = base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
    headers = [{"name": "From", "value": sender}, {"name": "To", "value": PREVIEW_MAILBOX},
               {"name": "Subject", "value": subject}, {"name": "Message-ID", "value": f"<{mid}@preview.example.com>"}]
    return {"id": mid, "threadId": f"t-{mid}", "labelIds": list(labels), "snippet": text[:80],
            "internalDate": str(int(when.timestamp() * 1000)),
            "payload": {"mimeType": "text/plain", "headers": headers, "body": {"data": data, "size": len(text)}}}


def seed_uhaul_mail() -> int:
    """Preview only, with the inbox and U-Haul switched on and no mailbox yet: a made-up mailbox holding U-Haul
    emails. Two came in "before" (for the Bring in U-Haul emails button) and one arrives as new mail, so it lands
    on the U-Haul page by itself. The mailbox has no Gmail sign-in, so nothing is ever sent."""
    from app import uhaul
    from app.mail_model import MailAccount
    if not preview_mode() or not uhaul.enabled() or os.getenv("MAIL_INBOX_ENABLED", "").strip().lower() != "true":
        return 0
    with SessionLocal() as db:
        if db.query(MailAccount).count() or not uhaul.ready(db):
            return 0
        fill_uhaul_mailbox(db)
        db.commit()
    return 4


def fill_uhaul_mailbox(db) -> None:
    """Adds the made-up U-Haul mailbox to db (the caller commits). Shared by the preview and the phone and
    computer walkthrough."""
    from app import mail_sync
    from app.mail_model import MailAccount
    now = datetime.now(PHOENIX)
    acct = MailAccount(address=PREVIEW_MAILBOX, status="connected", history_id="preview")
    db.add(acct)
    db.flush()
    older = [
        ("pv-rpo", "Repair Dispatch <721_rdm@uhaul.com>", "U-Haul Down Equipment RPO 478-00555CC",
         "RPO: 478-00555CC\nEstimated amount: $ 225\n\nNotes:\n\nMade-up preview: liftgate won't close\n\n"
         "Equipment Info\nEquipment #: 5108 DC 1111X\nYear/Make/Model: 2019 / Ford / E350\n", now - timedelta(days=3)),
        ("pv-old-roadside", "U-Haul <noreply@roadside.uhaul.com>", "U-Haul Customer Casey Example needs roadside assistance!",
         "Can you help? Made-up preview offer from two days ago, no link.", now - timedelta(days=2)),
        ("pv-coi", "Vendor Portal <vendors@uhaul.com>", "Please upload COI to Vendor Portal",
         "Made-up preview: your certificate has expired.", now - timedelta(days=1)),
    ]
    for mid, sender, subject, text, when in older:
        mail_sync.store_message(db, acct, _raw_mail(mid, sender, subject, text, when), alert=False)
    mail_sync.store_message(db, acct, _raw_mail(
        "pv-live", "U-Haul <noreply@roadside.uhaul.com>", "U-Haul Customer Jordan Sample needs roadside assistance!",
        "Can you help? Made-up preview offer that just came in, no link.", now - timedelta(minutes=2),
        labels=("INBOX", "UNREAD")), alert=True)


def seed_mobile() -> int:
    """Preview only, with port to port switched on: one made-up mobile job booked for today, so the Port to port
    card and the phone links can be tried. Its job site is Glendale City Hall, a public building."""
    from app import port_times
    from app.appointment_model import Appointment
    if not preview_mode() or not port_times.enabled():
        return 0
    today = datetime.now(PHOENIX).replace(hour=14, minute=0, second=0, microsecond=0)
    with SessionLocal() as db:
        booked = (db.query(Appointment).filter(Appointment.location == "mobile",
                                               Appointment.starts_at >= today.replace(hour=0),
                                               Appointment.starts_at < today.replace(hour=0) + timedelta(days=1)).count())
        if booked:
            return 0
        customer = Customer(first_name="Robin", last_name="Sample", phone="(602) 555-0199", email="robin@example.com",
                            address="5850 W Glendale Ave, Glendale, AZ 85301")
        db.add(customer)
        db.flush()
        vehicle = Vehicle(customer_id=customer.id, year=2014, make="Chevrolet", model="Silverado", vin="TESTVIN0000000099")
        db.add(vehicle)
        db.flush()
        order = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status="approval_received",
                            concern="Made-up preview mobile job: no start at the customer's place.",
                            public_token=secrets.token_urlsafe(32))
        db.add(order)
        db.flush()
        db.add(Appointment(repair_order_id=order.id, resource_id="mobile-1", starts_at=today, ends_at=today + timedelta(hours=2),
                           status="confirmed", location="mobile", travel_before_minutes=30))
        db.commit()
    return 1
