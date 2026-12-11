"""Made-up records for a disposable preview. Runs only in preview mode, and only on an empty database."""
import os
import secrets
from datetime import datetime, timedelta, timezone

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
    from app import business_settings, cost_model, lead_model, port_times, push_model, customer_links, scan_reports  # noqa: F401  register every table for the preview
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
            seed_questions()
            seed_customer_link()
            seed_job_media()
            seed_reply_sheet()
            seed_scans()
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
    seed_questions()
    seed_customer_link()
    seed_job_media()
    seed_reply_sheet()
    seed_scans()
    return True


def seed_questions() -> int:
    """Preview only, with tasks switched on and nothing asked yet: a made-up question, two ideas, a callback for
    tomorrow and two customer texts that didn't go out, so Questions for you can be tried. Nothing is sent."""
    from app import owner_questions, suggestions
    from app.dispatch_model import DispatchItem, DispatchOutbound
    from app.imperial_task_model import PERSONAL_CATEGORY, QUESTION_CATEGORY, ImperialTask
    from app.routes import imperial_tasks
    if not preview_mode() or not imperial_tasks.enabled():
        return 0
    with SessionLocal() as db:
        if db.query(ImperialTask).filter(ImperialTask.category == QUESTION_CATEGORY).count():
            return 0
        owner_questions.ask(db, "preview", "Should I book the made-up Fusion for Tuesday at 2?", about="Preview job 1",
                            options=["Yes", "Not yet"], task_key="preview-1")
        owner_questions.ask(db, "preview", "Which day works for the sample brake job?", about="Preview job 2",
                            options=["Monday", "Wednesday", "Friday"], task_key="preview-2")
        suggestions.add(db, "preview", "Made-up idea: text a reminder the day before each booking",
                        "Fewer no-shows on the calendar.", "small", None, "Preview sample")
        approved, _ = suggestions.add(db, "preview", "Made-up idea: one-tap reorder of shop rags",
                                      "Saves a trip to the store.", "quick", None, "Preview sample")
        suggestions.decide(db, approved.id, "approve", "preview")
        db.add(ImperialTask(title="Call back the sample customer about the A/C", source="preview",
                            external_id="preview-callback", category=PERSONAL_CATEGORY, status="open",
                            due_at=datetime.now(timezone.utc) + timedelta(days=1, hours=2)))
        item = DispatchItem(quo_conversation_id="preview-conv", customer_phone="+16025550101",
                            last_message_id="preview-msg", summary="Made-up customer asked when the deposit is due")
        db.add(item)
        db.flush()
        db.add_all([DispatchOutbound(dedupe_key="preview:dashboard:1", kind="dashboard_reply", status="failed",
                                     item_id=item.id),
                    DispatchOutbound(dedupe_key="preview:reply:2", kind="customer", status="skipped", item_id=item.id)])
        db.commit()
    return 1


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


def _sample_png(width: int, height: int, top: tuple, bottom: tuple) -> bytes:
    """A plain two-colour gradient picture, so preview photos need no real customer's pictures."""
    import struct
    import zlib
    rows = []
    for y in range(height):
        t = y / max(height - 1, 1)
        px = bytes(int(a + (b - a) * t) for a, b in zip(top, bottom))
        rows.append(b"\x00" + px * width)
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))


LINK_JOB_CONCERN = "Made-up preview job for the customer link: oil change and inspection, leak found."


def seed_customer_link() -> int:
    """Preview only: one finished made-up job shaped like an oil change and inspection with a leak found, with
    inspection findings, a recommended repair and a few made-up pictures, so the customer link can be tried."""
    import json as _json
    from app.models import RoAttachment, RoInspectionItem
    if not preview_mode():
        return 0
    with SessionLocal() as db:
        if db.query(RepairOrder).filter(RepairOrder.concern == LINK_JOB_CONCERN).first() is not None:
            return 0
        customer = Customer(first_name="Casey", last_name="Sample", phone="(602) 555-0177", email="casey@example.com")
        db.add(customer)
        db.flush()
        vehicle = Vehicle(customer_id=customer.id, year=2014, make="Audi", model="Q5", vin="TESTVIN0000000077",
                          mileage=118000)
        db.add(vehicle)
        db.flush()
        order = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status="complete", concern=LINK_JOB_CONCERN,
                            mileage_in=118000, public_token=secrets.token_urlsafe(32))
        db.add(order)
        db.flush()
        lines = [
            LineItem(repair_order_id=order.id, description="Oil change, full synthetic", item_type="labor",
                     quantity=1, unit_price=79.99, approval="approved"),
            LineItem(repair_order_id=order.id, description="Multi-point inspection", item_type="labor",
                     quantity=1, unit_price=158.81, approval="approved"),
            LineItem(repair_order_id=order.id, description="Inspection discount", item_type="discount",
                     quantity=1, unit_price=-18.80, taxable=False),
            LineItem(repair_order_id=order.id, description="OPTIONAL: Oil pan gasket, labor", item_type="labor",
                     quantity=1, unit_price=591.74, approval="pending"),
            LineItem(repair_order_id=order.id, description="OPTIONAL: Oil pan gasket", item_type="part",
                     quantity=1, unit_price=69.46, approval="pending"),
            LineItem(repair_order_id=order.id, description="OPTIONAL: Engine air filter", item_type="part",
                     quantity=1, unit_price=50.01, approval="pending"),
        ]
        db.add_all(lines)
        db.flush()
        db.add_all([
            RoInspectionItem(repair_order_id=order.id, area="Fluids and leaks", condition="now",
                             note="Oil seeping from the oil pan gasket.", recorded_by="preview-seed"),
            RoInspectionItem(repair_order_id=order.id, area="Filters", condition="watch",
                             note="Engine air filter is dirty.", recorded_by="preview-seed"),
            RoInspectionItem(repair_order_id=order.id, area="Tires and tread", condition="good", recorded_by="preview-seed"),
            RoInspectionItem(repair_order_id=order.id, area="Brakes", condition="good", recorded_by="preview-seed"),
        ])
        pics = [("leak-1.png", None, (60, 40, 30), (20, 15, 10)), ("leak-2.png", None, (80, 60, 40), (30, 20, 15)),
                ("filter.png", lines[5].id, (200, 190, 160), (110, 100, 80)),
                ("service-reset.png", None, (30, 30, 60), (10, 10, 20)),
                ("shop-only.png", None, (90, 90, 90), (40, 40, 40))]
        atts = []
        for name, line_id, top, bottom in pics:
            data = _sample_png(320, 240, top, bottom)
            att = RoAttachment(repair_order_id=order.id, line_item_id=line_id, filename=name, content_type="image/png",
                               size=len(data), data=data,
                               visibility="internal" if name == "shop-only.png" else "customer", uploaded_by="preview-seed")
            db.add(att)
            atts.append(att)
        db.flush()
        from app import customer_links
        if customer_links.table_ready(db):
            customer_links.save(db, order.id, "preview-seed", top_note="Made-up preview: your car is ready for pickup.",
                                photo_notes={str(atts[0].id): {"caption": "Oil seeping at the pan (made-up picture)",
                                                               "area": "Fluids and leaks"},
                                             str(atts[1].id): {"caption": "Drips under the engine (made-up picture)",
                                                               "area": "Fluids and leaks"},
                                             str(atts[2].id): {"caption": "Dirty air filter (made-up picture)", "area": ""},
                                             str(atts[3].id): {"caption": "Service reminder reset (made-up picture)",
                                                               "area": ""}})
        db.commit()
    return 1


JOB_MEDIA_CONCERN = "Made-up preview job for photos and videos on each estimate job."
SAMPLE_CLIP = __import__("pathlib").Path(__file__).with_name("preview_data") / "sample-clip.mp4"


def seed_job_media() -> int:
    """Preview only: a made-up estimate with two jobs waiting on the customer, each with a made-up picture, a short
    test-pattern video and a why note, so photos and videos under each job can be tried on the link and approval page."""
    from app.models import RoAttachment
    if not preview_mode():
        return 0
    with SessionLocal() as db:
        if db.query(RepairOrder).filter(RepairOrder.concern == JOB_MEDIA_CONCERN).first() is not None:
            return 0
        customer = Customer(first_name="Robin", last_name="Sample", phone="(602) 555-0188", email="robin@example.com")
        db.add(customer)
        db.flush()
        vehicle = Vehicle(customer_id=customer.id, year=2012, make="Cadillac", model="Escalade", vin="TESTVIN0000000088",
                          mileage=164000)
        db.add(vehicle)
        db.flush()
        order = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status="waiting_approval", concern=JOB_MEDIA_CONCERN,
                            mileage_in=164000, public_token=secrets.token_urlsafe(32))
        db.add(order)
        db.flush()
        db.add_all([
            LineItem(repair_order_id=order.id, description="[Front air struts] Shock kit", item_type="part",
                     quantity=1, unit_price=400.00, approval="pending"),
            LineItem(repair_order_id=order.id, description="[Front air struts] Labor", item_type="labor",
                     quantity=2, unit_price=150.00, approval="pending"),
            LineItem(repair_order_id=order.id, description="[Front wheel bearings] Hub bearings, pair", item_type="part",
                     quantity=1, unit_price=180.00, approval="pending"),
            LineItem(repair_order_id=order.id, description="[Front wheel bearings] Labor", item_type="labor",
                     quantity=1.5, unit_price=150.00, approval="pending"),
        ])
        clip = SAMPLE_CLIP.read_bytes() if SAMPLE_CLIP.exists() else b""
        media = [("strut-leak.png", "Front air struts", "image/png", _sample_png(320, 240, (70, 60, 50), (20, 20, 20)),
                  "Air strut leaking (made-up picture)"),
                 ("strut-sag.mp4", "Front air struts", "video/mp4", clip, "Truck sitting low (made-up test video)"),
                 ("bearing-noise.mp4", "Front wheel bearings", "video/mp4", clip, "Bearing noise (made-up test video)"),
                 ("bearing-shop-only.png", "Front wheel bearings", "image/png",
                  _sample_png(320, 240, (90, 90, 90), (40, 40, 40)), "")]
        atts = []
        for name, job, kind, data, _caption in media:
            if not data:
                continue
            att = RoAttachment(repair_order_id=order.id, estimate_job=job, filename=name, content_type=kind,
                               size=len(data), data=data, uploaded_by="preview-seed",
                               visibility="internal" if "shop-only" in name else "customer")
            db.add(att)
            atts.append((att, _caption))
        db.flush()
        from app import customer_links
        if customer_links.table_ready(db):
            customer_links.save(
                db, order.id, "preview-seed",
                photo_notes={str(a.id): {"caption": c, "area": ""} for a, c in atts if c},
                job_notes={"Front air struts": "Both front air struts leak, so the truck sits low overnight.\n"
                                               "This swaps them for regular shocks and springs (made-up note).",
                           "Front wheel bearings": "Both front bearings hum at highway speed (made-up note)."})
        db.commit()
    return 1


REPLY_SHEET_CONCERN = "Made-up preview job for the text alert reply sheet."


def seed_reply_sheet() -> int:
    """Preview only: two made-up texts waiting on the shop (one from a customer with a job, one from a new
    number), so a text alert's reply sheet can be opened and tried. Replies only reach the send queue,
    which no test copy sends from; the numbers are 555 numbers."""
    from datetime import timezone
    from app.dispatch_model import DispatchItem
    from app.models import Communication, JobDeposit
    if not preview_mode():
        return 0
    with SessionLocal() as db:
        if db.query(RepairOrder).filter(RepairOrder.concern == REPLY_SHEET_CONCERN).first() is not None:
            return 0
        now = datetime.now(timezone.utc)
        customer = Customer(first_name="Pat", last_name="Sample", phone="+16025550188", email="pat@example.com")
        db.add(customer)
        db.flush()
        vehicle = Vehicle(customer_id=customer.id, year=2016, make="BMW", model="X3", vin="TESTVIN0000000088",
                          mileage=82815)
        db.add(vehicle)
        db.flush()
        order = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status="in_progress",
                            concern=REPLY_SHEET_CONCERN, mileage_in=82815, public_token=secrets.token_urlsafe(32))
        db.add(order)
        db.flush()
        db.add_all([
            LineItem(repair_order_id=order.id, description="Water pump, labor", item_type="labor", quantity=2,
                     unit_price=150, approval="approved"),
            LineItem(repair_order_id=order.id, description="Thermostat, labor", item_type="labor", quantity=1,
                     unit_price=50, approval="declined"),
            JobDeposit(repair_order_id=order.id, amount=100, method="cash"),
            Communication(customer_id=customer.id, direction="outbound", channel="sms",
                          body="Made-up preview: your pump came in, we start on it today. - Jae",
                          created_at=(now - timedelta(hours=3)).replace(tzinfo=None)),
            Communication(customer_id=customer.id, direction="inbound", channel="sms",
                          body="Made-up preview: ok thanks", created_at=(now - timedelta(hours=2, minutes=50)).replace(tzinfo=None)),
        ])
        db.add(DispatchItem(quo_conversation_id="PREVIEW-CN-1", customer_phone="+16025550188", customer_id=customer.id,
                            vehicle_id=vehicle.id, vehicle_text="2016 BMW X3", status="needs_owner",
                            summary="Made-up preview: is my X3 ready today? I can grab it after 5.",
                            last_message_id="PREVIEW-MSG-1", approval_reasons='["customer_reply"]'))
        db.add(DispatchItem(quo_conversation_id="PREVIEW-CN-2", customer_phone="+16025550199",
                            status="needs_owner", summary="Made-up preview: hi do you guys do brakes on a 2015 Camry?",
                            last_message_id="PREVIEW-MSG-2", approval_reasons='["customer_reply"]'))
        db.commit()
    return 1


SCAN_CONCERN = "Made-up preview job for scan reports."
_SCAN_HOST = "https://preview.dbscar.com/made-up/"


def _scan_pdf(kind: str, make: str, model: str, year: int, vin: str, miles: int, when: str, modules: list) -> bytes:
    """A made-up all-system scan report laid out like the scan tool's (Pre-Repair or Post-Repair)."""
    import io
    from reportlab.pdfgen import canvas
    lines = ["Vehicle Diagnostic Report", kind, f"Year:{year}", f"Make:{make}", f"Model:{model}", f"VIN:{vin}",
             f"Odometer:{miles} miles", "Shop Name:Made-up preview", f"Test Time:{when}"]
    bad = [m for m in modules if m[1]]
    if bad:
        lines.append("The following systems is abnormal:")
        for system, codes in bad:
            lines += [system, f"DTC ({len(codes)})"]
            for n, (code, text, state) in enumerate(codes, 1):
                lines += [f"{n}.{code} {text}", state]
    ok = [m[0] for m in modules if not m[1]]
    if ok:
        lines.append("The following systems are OK:")
        lines += [f"{n}.{name}" for n, name in enumerate(ok, 1)]
    lines += ["Disclaimer", "Made-up preview report, not a real car."]
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    y = 800
    for line in lines:
        c.drawString(40, y, line)
        y -= 14
    c.showPage()
    c.save()
    return buf.getvalue()


def seed_scans() -> int:
    """Preview only, once the scan_reports table exists and holds no scans: made-up jobs and made-up scan tool
    emails run through the normal intake, so each case can be tried: a pre and post scan that file themselves,
    a VIN on two open jobs, a VIN only on a closed job and a VIN on no vehicle (each asks in Questions for you).
    The made-up report files are handed to the intake here; nothing is fetched from the internet or sent."""
    from app import mail_sync, scan_reports
    from app.mail_model import MailAccount
    if not preview_mode():
        return 0
    engine_mods = [("DME (Digital Motor Electronics)", [("130308", "Oxygen sensor before catalytic converter, signal implausible", "Active/Static"),
                                                        ("2A2D00", "Intake camshaft position sensor, short circuit to ground", "Passive/Sporadic")]),
                   ("ACSM (Crash Safety Module)", [("930B0A", "Seat occupancy detection, open circuit", "Permanent")]),
                   ("EGS (Transmission)", []), ("DSC (Dynamic Stability Control)", [])]
    after_mods = [("DME (Digital Motor Electronics)", [("130308", "Oxygen sensor before catalytic converter, signal implausible", "Passive/Sporadic")]),
                  ("ACSM (Crash Safety Module)", []), ("EGS (Transmission)", []), ("DSC (Dynamic Stability Control)", [])]
    cars = [  # (first name, make, model, year, VIN, job statuses)
        ("Avery", "BMW", "X3 xDrive28i", 2016, "5UXTEST0000000001", ["in_progress"]),
        ("Jordan", "Volkswagen", "Tiguan SE", 2020, "3VVTEST0000000002", ["intake", "intake"]),
        ("Morgan", "Audi", "Q5", 2012, "WA1TEST0000000004", ["delivered"]),
        ("Riley", "Kia", "Sportage", 2014, None, ["intake"]),
    ]
    files: dict[str, bytes] = {}
    mails = []
    now = datetime.now(PHOENIX)
    with SessionLocal() as db:
        if not scan_reports.ready(db) or db.query(scan_reports.ScanReport).count():
            return 0
        for first, make, model, year, vin, statuses in cars:
            customer = Customer(first_name=first, last_name="Sample", phone="(602) 555-0188", email=f"{first.lower()}@example.com")
            db.add(customer)
            db.flush()
            vehicle = Vehicle(customer_id=customer.id, year=year, make=make, model=model, vin=vin, mileage=80000)
            db.add(vehicle)
            db.flush()
            for status in statuses:
                db.add(RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status=status, concern=SCAN_CONCERN,
                                   public_token=secrets.token_urlsafe(32)))
        db.flush()
        reports = [
            ("pv-scan-1", "BMW", "X3 xDrive28i", 2016, "5UXTEST0000000001", "Pre-Repair", engine_mods, 82815, 240),
            ("pv-scan-2", "BMW", "X3 xDrive28i", 2016, "5UXTEST0000000001", "Post-Repair", after_mods, 82821, 30),
            ("pv-scan-3", "VOLKSWAGEN", "Tiguan SE", 2020, "3VVTEST0000000002", "Pre-Repair",
             [("Battery Energy Management", [("B1802F1", "NV-Energy Management - Alarm Triggered", "Passive/Sporadic")])], 102227, 90),
            ("pv-scan-4", "AUDI", "Q5", 2012, "WA1TEST0000000004", "Pre-Repair",
             [("Engine Electronics", [("P0299", "Turbocharger underboost", "Active")])], 141000, 60),
            ("pv-scan-5", "KIA", "Sportage", 2014, "KNDTEST0000000003", "Pre-Repair",
             [("Engine", [("P0420", "Catalyst system efficiency below threshold", "Active")])], 120500, 20),
        ]
        acct = db.query(MailAccount).first()
        if acct is None:
            acct = MailAccount(address=PREVIEW_MAILBOX, status="connected", history_id="preview")
            db.add(acct)
            db.flush()
        for mid, make, model, year, vin, kind, mods, miles, ago in reports:
            when = now - timedelta(minutes=ago)
            url = f"{_SCAN_HOST}{mid}.pdf"
            files[url] = _scan_pdf(kind, make, model, year, vin, miles, when.strftime("%Y-%m-%d %H:%M:%S"), mods)
            subject = f"{make}_{vin}_AllSystem_{when.strftime('%Y%m%d%H%M%S')}.pdf"
            mails.append(_raw_mail(mid, "LAUNCH <diagnostic_report@cnlaunch.com>", subject,
                                   f"Your diagnostic report is ready. Made-up preview link: {url}", when))
        for raw in mails:
            mail_sync.store_message(db, acct, raw, alert=False)
        db.flush()
        scan_reports.process_waiting(db, fetch=lambda url: files[url], limit=20)
        db.commit()
    return len(mails)
