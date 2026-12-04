"""Creates a throwaway SQLite database with made-up data for the app walkthrough."""
import secrets
from datetime import datetime, timedelta, timezone

from app.appointment_model import Appointment, BookingSlot  # noqa: F401
from app.auth import hash_password
from app.database import Base, SessionLocal, engine
from app.dispatch_model import DispatchItem
from app.security import UserMfa  # noqa: F401
from app.models import Customer, Invoice, LineItem, Payment, RepairOrder, User, Vehicle, RoAttachment

import app.business_settings  # noqa: F401  registers the settings tables
from app.imperial_task_model import ImperialTask, ImperialTaskAudit
Base.metadata.create_all(engine)
db = SessionLocal()
db.add(User(id=1, username="walkthrough", full_name="Test Owner", password_hash=hash_password("walkthrough-only-pass"), role="owner"))
db.add(User(id=2, username="tech", full_name="Test Tech", password_hash=hash_password("walkthrough-only-pass"), role="tech"))
db.add(User(id=3, username="office", full_name="Test Office", password_hash=hash_password("walkthrough-only-pass"), role="office"))
db.add(User(id=4, username="manager", full_name="Test Admin", password_hash=hash_password("walkthrough-only-pass"), role="admin"))
for n, (first, last) in enumerate([("Pat", "Sample"), ("Lee", "Testcase"), ("Sam", "Example"), ("Alex", "Placeholder")], 1):
    db.add(Customer(id=n, first_name=first, last_name=last, phone=f"602555010{n}", email=f"{first.lower()}@example.com"))
    db.add(Vehicle(id=n, customer_id=n, year=2015 + n, make="Ford", model="Fusion", vin=f"TESTVIN000000000{n}", mileage=90000 + n))
statuses = ["intake", "diagnosing", "waiting_parts", "in_progress", "waiting_approval", "complete"]
for n, status in enumerate(statuses, 1):
    customer = (n - 1) % 4 + 1
    db.add(RepairOrder(id=n, customer_id=customer, vehicle_id=customer, status=status, concern=f"Sample concern number {n} with a longer description to test wrapping on a phone screen", public_token=secrets.token_urlsafe(16)))
    db.add(LineItem(repair_order_id=n, description="Sample labor", item_type="labor", quantity=2, unit_price=150))
    db.add(LineItem(repair_order_id=n, description="Sample part", item_type="part", quantity=1, unit_price=89.99))
db.flush()  # RoAttachment has no ORM relationship to RepairOrder, so write the jobs first or Postgres rejects the link
# A made-up findings and options PDF the office shared on job 1, so the customer link's report card is checked
# at phone and desktop size.
db.add(RoAttachment(repair_order_id=1, filename="Sample_Findings_and_Options.pdf", content_type="application/pdf",
                    data=b"%PDF-1.4\n% made-up sample report\n%%EOF\n", size=40, visibility="customer",
                    uploaded_by="walkthrough"))
db.add(Invoice(id=1, repair_order_id=6, subtotal=389.99, tax_amount=34.12, total=424.11, status="sent"))
db.add(Invoice(id=2, repair_order_id=5, subtotal=389.99, tax_amount=34.12, total=424.11, status="paid"))
db.add(Payment(invoice_id=2, amount=424.11, method="cash"))
now = datetime.now(timezone.utc)
for n, (status, urgency, category, summary, draft) in enumerate([
    ("needs_owner", "urgent", "arrival", "I'm here", "Thanks, we'll be right with you."),
    ("needs_owner", "normal", "pricing", "How much for brakes on a 2019 Ford Edge?", "We can look at that today."),
    ("needs_owner", "safety", "repair", "Fuel leak and strong smell", None),
    ("approved", "normal", "scheduling", "Can I come Tuesday?", "Yes, Tuesday works."),
    ("routine", "normal", "general", "Thanks", ""),
], 1):
    db.add(DispatchItem(id=n, quo_conversation_id=f"CNsample{n}", last_message_id=f"MSGsample{n}", customer_phone=f"+1602555010{n}", status=status, urgency=urgency,
                        category=category, summary=summary, proposed_action="Review the message and reply.", draft_reply=draft,
                        approval_reasons='["customer_reply"]', contact_name=f"Sample Contact {n}", updated_at=now - timedelta(hours=n), created_at=now - timedelta(hours=n)))
# Made-up open times for the public booking walkthrough: weekdays 11 AM, 1 PM and 3 PM Phoenix.
from zoneinfo import ZoneInfo
phoenix_today = datetime.now(ZoneInfo("America/Phoenix")).replace(hour=0, minute=0, second=0, microsecond=0)
for offset in range(2, 12):
    day = phoenix_today + timedelta(days=offset)
    if day.weekday() > 4:
        continue
    for hour in (11, 13, 15):
        start = day.replace(hour=hour)
        db.add(BookingSlot(resource_id="bay-1", starts_at=start.astimezone(timezone.utc), ends_at=(start + timedelta(hours=1)).astimezone(timezone.utc)))
# Publish the Terms and Privacy pages so the walkthrough checks them as customers see them.
from app import security_controls
security_controls.save(db, {"terms_published": True, "privacy_notice_published": True}, "walkthrough")
db.commit()
# Made-up assistant keys for the Settings key check: one in use, and one extra per screen size to revoke.
from app import agent_keys, port_times  # noqa: F401  registers their tables
import app.main  # noqa: F401  registers every other table (leads, mail, referrals, costs) so switched-on pages have them
Base.metadata.create_all(engine)
agent_keys.issue(db, 1, "Claude connector", ["customers:read", "estimates:read"], 90)
for size in ("phone", "desktop"):
    agent_keys.issue(db, 1, f"Extra {size}", ["customers:read"], 30)
if engine.dialect.name == "postgresql":
    from sqlalchemy import text
    for table in ("users", "customers", "vehicles", "repair_orders", "invoices", "dispatch_items"):
        db.execute(text(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT max(id) FROM {table}))"))
    db.commit()
# A made-up U-Haul mailbox (Dec 4): one roadside offer arrives as new mail and lands on the U-Haul page by itself;
# older U-Haul mail waits for the Bring in U-Haul emails button. Nothing reaches Gmail or U-Haul. It runs after the
# id counters are moved past the made-up rows above, because its email alert adds a new message-queue row.
import os
from app import uhaul
if uhaul.enabled() and os.getenv("MAIL_INBOX_ENABLED", "").strip().lower() == "true" and uhaul.ready(db):
    from app import preview_seed
    preview_seed.fill_uhaul_mailbox(db)
    db.commit()
db.close()
print("seeded")
