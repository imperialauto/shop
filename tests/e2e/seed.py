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
# Made-up things waiting on the owner for Questions for you: one per device so each can tap its own.
from app.dispatch_model import DispatchOutbound
from app.imperial_task_model import PERSONAL_CATEGORY, QUESTION_CATEGORY
import json as _json
db.add(ImperialTask(title="Should I book the made-up Fusion for Tuesday at 2?", source="claude_question", external_id="e2e-q1",
                    category=QUESTION_CATEGORY, status="open", project_key="e2e-q1",
                    details=_json.dumps({"question": "Should I book the made-up Fusion for Tuesday at 2?", "about": "Sample job 1",
                                         "options": ["Yes", "Not yet"], "task_key": "e2e-q1"})))
for device in ("phone", "desktop"):
    question = f"Which day works for the sample {device} brake job?"
    db.add(ImperialTask(title=question, source="claude_question", external_id=f"e2e-q-{device}", category=QUESTION_CATEGORY,
                        status="open", project_key=f"e2e-q-{device}",
                        details=_json.dumps({"question": question, "options": ["Monday", "Wednesday"], "task_key": f"e2e-q-{device}"})))
    idea = f"Made-up idea for {device}"
    db.add(ImperialTask(title=idea, source="claude_suggestion", external_id=f"e2e-s-{device}", category="claude_suggestion",
                        status="open", details=_json.dumps({"title": idea, "why": "Sample reason.", "stage": "suggested"})))
db.add(ImperialTask(title="Call back the sample customer about the A/C", source="walkthrough", external_id="e2e-callback",
                    category=PERSONAL_CATEGORY, status="open", due_at=now + timedelta(days=1, hours=2)))
db.add_all([DispatchOutbound(dedupe_key="e2e:dashboard:1", kind="dashboard_reply", status="failed", item_id=2),
            DispatchOutbound(dedupe_key="e2e:reply:2", kind="customer", status="skipped", item_id=2)])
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
# A made-up RV starter job with the Dec 4 2026 amounts, so the customer's link is checked at phone and
# desktop size: job 7 still waiting on approval (with $0 no-charge lines), jobs 8 and 9 (phone, desktop) with
# invoice 1030 for $1,100.00 and a sign-off to sign, job 10 paid in full with its receipt.
from app.invoice_signoff import InvoiceSignoff
from app.routes.invoices import totals_for
RV_APPROVED = [("Mobile diesel diagnostic", "labor", 1, 150.0), ("Starter motor, new", "part", 1, 517.49),
               ("Remove and replace starter (mobile, diesel)", "labor", 2, 175.0),
               ("Clean battery and starter cable terminals", "labor", 0.5, 175.0), ("Shop supplies", "misc", 1, 43.75),
               ("Diagnostic fee waived", "discount", 1, -150.0)]
RV_DIAG = ("Starting circuit diagnosis Nov 30 (0.5 hr, diesel rate)", "labor", 0.5, 175.0)
RV_OPTION = [("OPTIONAL, Option 1 Temporary push-button start: push button switch", "part", 1, 15.43),
             ("OPTIONAL, Option 1 Temporary push-button start: install (2.0 hr)", "labor", 2, 175.0)]
RV_FREE = [("NO CHARGE: Warranty starter swap", "labor", 1, 0.0), ("NO CHARGE: Both rear start relays replaced", "misc", 1, 0.0)]
RV_STATEMENTS = ("I authorized the work on this invoice, and the starter work is done.\n"
                 "These were at no charge to me: warranty starter swap and both rear start relays.\n"
                 "$1,100.00 is the full amount I owe for this work.\n"
                 "At my request the shop installs my own push-button as a temporary get-by. There is no warranty on it.")
db.add(Customer(id=5, first_name="Rory", last_name="Sample", phone="6025550105", email="rory@example.com"))
db.add(Vehicle(id=5, customer_id=5, year=2001, make="Damon", model="Escaper", vin="TESTVIN0000000005"))
for ro_id, token in ((7, "walkthrough-rv-estimate-token"), (8, "walkthrough-rv-invoice-phone"),
                     (9, "walkthrough-rv-invoice-desktop"), (10, "walkthrough-rv-receipt-token")):
    db.add(RepairOrder(id=ro_id, customer_id=5, vehicle_id=5, status="in_progress", concern="No crank, no start", public_token=token))
    db.flush()
    invoiced = ro_id != 7
    for group, approval in ((RV_APPROVED, "approved"), ([RV_DIAG], "approved" if invoiced else "pending"),
                            (RV_OPTION, "declined" if invoiced else "pending"), (RV_FREE, "approved" if invoiced else "pending")):
        for d, kind, qty, price in group:
            db.add(LineItem(repair_order_id=ro_id, description=d, item_type=kind, quantity=qty, unit_price=price,
                            approval=approval, taxable=kind == "part"))
    if invoiced:
        db.add(LineItem(repair_order_id=ro_id, description="Courtesy adjustment to the agreed $1,100.00", item_type="discount",
                        quantity=1, unit_price=-33.85, approval="approved", taxable=False))
        db.flush()
        ro = db.get(RepairOrder, ro_id)
        db.refresh(ro)
        subtotal, rate, tax, total = totals_for([li for li in ro.line_items if li.billable])
        assert total == 1100.00, total
        inv = Invoice(id=ro_id, repair_order_id=ro_id, subtotal=subtotal, tax_rate=rate, tax_amount=tax, total=total,
                      status="paid" if ro_id == 10 else "sent")
        db.add(inv)
        db.flush()
        db.add(InvoiceSignoff(invoice_id=inv.id, reference="1030", statements=RV_STATEMENTS,
                              receipt_note="Push-button start: customer's own part, no warranty.", created_by="walkthrough"))
        if ro_id == 10:
            db.add(Payment(invoice_id=inv.id, amount=1100.00, method="zelle", reference="sample"))
db.add(RoAttachment(repair_order_id=7, filename="starter.jpg", content_type="image/png", size=68, visibility="customer",
                    uploaded_by="walkthrough", data=bytes.fromhex(
                        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                        "1f15c4890000000d49444154789c63f8cfc0f01f0005000201a5d8e1b30000000049454e44ae426082")))
db.commit()
# A made-up estimate shaped like the Dec 5 Escalade (job 14): two jobs, each approved or declined whole, so photos
# and videos on each job are uploaded and played on the customer's link and approval page at phone and desktop size.
db.add(Customer(id=6, first_name="Robin", last_name="Sample", phone="6025550106", email="robin@example.com"))
db.add(Vehicle(id=6, customer_id=6, year=2012, make="Cadillac", model="Escalade", vin="TESTVIN0000000006"))
db.add(RepairOrder(id=11, customer_id=6, vehicle_id=6, status="waiting_approval", concern="Truck sits low, front clunk",
                   public_token="walkthrough-job-media-token"))
db.flush()
for d, kind, qty, price in (("[Front air struts] Shock kit", "part", 1, 400.0), ("[Front air struts] Labor", "labor", 2, 150.0),
                            ("[Front wheel bearings] Hub bearings", "part", 1, 180.0), ("[Front wheel bearings] Labor", "labor", 1.5, 150.0)):
    db.add(LineItem(repair_order_id=11, description=d, item_type=kind, quantity=qty, unit_price=price, approval="pending",
                    taxable=kind == "part"))
# The text alert reply sheet (Dec 7): a made-up customer with a job ($300 approved, $50 declined, $100 deposit,
# so $200 left) and four texts waiting on the shop: one per screen size to answer, one per screen size that
# someone else answers while the sheet is open.
from app.models import JobDeposit
db.add(Customer(id=20, first_name="Robin", last_name="Sheetcase", phone="+16025550120"))
db.add(Vehicle(id=20, customer_id=20, year=2016, make="BMW", model="X3", vin="TESTVIN0000000020", mileage=82815))
db.add(RepairOrder(id=20, customer_id=20, vehicle_id=20, status="in_progress", concern="Made-up reply sheet job",
                   public_token="walkthrough-reply-sheet-token"))
db.flush()
db.add(LineItem(repair_order_id=20, description="Water pump labor", item_type="labor", quantity=2, unit_price=150, approval="approved"))
db.add(LineItem(repair_order_id=20, description="Thermostat labor", item_type="labor", quantity=1, unit_price=50, approval="declined"))
db.add(JobDeposit(repair_order_id=20, amount=100, method="cash"))
for n in (20, 21, 22, 23):
    db.add(DispatchItem(id=n, quo_conversation_id=f"CNsheet{n}", last_message_id=f"MSGsheet{n}", customer_phone="+16025550120",
                        customer_id=20, vehicle_id=20, vehicle_text="2016 BMW X3", status="needs_owner", category="general",
                        summary=f"Is my X3 ready today? (sheet {n})", proposed_action="Review the message and reply.",
                        draft_reply="It should be ready after 4.", approval_reasons='["customer_reply"]',
                        updated_at=now - timedelta(days=1, minutes=n), created_at=now - timedelta(days=1, minutes=n)))
db.commit()
# A made-up finished battery job (Dec 7): the repair report on the customer's link. The shop-only tech notes hold a
# price and a reminder that must never reach the customer; a before and an after photo pair up under the repair.
from app.customer_links import CustomerLink
import json as _json
db.add(RepairOrder(id=12, customer_id=6, vehicle_id=6, status="complete", concern="Slow crank in the morning",
                   public_token="walkthrough-report-token",
                   tech_notes="[Dec 07 09:15 AM Jae] Battery cost us $142 at AutoZone\n[Dec 07 09:20 AM Jae] Ask him about the gas cap"))
db.flush()
db.add(LineItem(repair_order_id=12, description="[Battery] Battery replacement", item_type="labor", quantity=1,
                unit_price=75.0, approval="approved"))
_png = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                     "1f15c4890000000d49444154789c63f8cfc0f01f0005000201a5d8e1b30000000049454e44ae426082")
_pair = []
for _name in ("old-battery.png", "new-battery.png"):
    _att = RoAttachment(repair_order_id=12, estimate_job="Battery", filename=_name, content_type="image/png", size=len(_png),
                        visibility="customer", uploaded_by="walkthrough", data=_png)
    db.add(_att)
    db.flush()
    _pair.append(_att.id)
db.add(CustomerLink(repair_order_id=12, photo_notes=_json.dumps({
    str(_pair[0]): {"caption": "Old battery, corroded posts", "area": "", "stage": "before"},
    str(_pair[1]): {"caption": "New battery installed", "area": "", "stage": "after"}})))

# A made-up LAUNCH scan report waiting for its job (Dec 7), so the scan's own page is walked through on a phone and a
# computer. Its VIN is the made-up Escalade's above, so the page offers job 11.
from app.scan_reports import ScanReport
db.add(ScanReport(id=1, status="waiting", source="email", subject="Pre-Repair Report", vin="TESTVIN0000000006",
                  year=2012, make="Cadillac", model="Escalade", odometer=150123, tool="LAUNCH", report_type="codes",
                  codes='[{"system": "Engine", "code": "P0300", "text": "Random/Multiple Cylinder Misfire Detected", "state": "Current"}]',
                  ok_systems="[]", fingerprint="walkthrough-scan-1", filename="pre-repair.pdf", content_type="application/pdf",
                  data=b"%PDF-1.4\n%walkthrough\n", size=24))
# A made-up fleet customer (Dec 7): two vehicles with visits, so the fleet section on their customer link and booking
# from it are walked through on a phone and a computer. Visit 30 is done and unpaid ($217.00 labor + $142.00 part,
# 9.2% tax on the part = $372.06); visit 31 waits on approval.
db.add(Customer(id=30, first_name="Dale", last_name="Fleetcase", phone="6025550130", email="dale@example.com",
                customer_type="fleet", fleet_name="Fleetcase Rentals"))
db.add(Vehicle(id=30, customer_id=30, year=2020, make="Volkswagen", model="Tiguan", vin="TESTVIN0000000030"))
db.add(Vehicle(id=31, customer_id=30, year=2016, make="BMW", model="X3", vin="TESTVIN0000000031"))
db.add(RepairOrder(id=30, customer_id=30, vehicle_id=30, status="complete", concern="Battery dead",
                   public_token="walkthrough-fleet-tiguan"))
db.add(RepairOrder(id=31, customer_id=30, vehicle_id=31, status="waiting_approval", concern="Inspection and oil change",
                   public_token="walkthrough-fleet-x3"))
db.add(LineItem(repair_order_id=30, description="Battery replacement", item_type="labor", quantity=1, unit_price=217,
                approval="approved"))
db.add(LineItem(repair_order_id=30, description="Battery H5", item_type="part", quantity=1, unit_price=142,
                approval="approved"))
db.add(LineItem(repair_order_id=31, description="Basic inspection", item_type="labor", quantity=1, unit_price=75,
                approval="pending"))
db.commit()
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
