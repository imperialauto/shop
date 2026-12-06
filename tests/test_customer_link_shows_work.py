"""The customer's link shows the real work, prices and totals, never "(null)" or an empty list, and the
invoice sign-off is signed on the website with time and IP and gives a receipt once paid.

Amounts are the Dec 4 2026 RV starter job (approved $1,046.35, agreed $1,100.00); names are made up.
"""
import re
import unittest
from unittest.mock import patch

import fixture_environment  # noqa: F401 -- disposable sqlite before app imports
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import approval_options, business_settings as store, line_changes
from app.auth import hash_password
from app.database import Base, get_db
from app.invoice_signoff import InvoiceSignoff
from app.main import app
from app.models import Customer, Invoice, LineItem, Payment, RepairOrder, RoAttachment, User, Vehicle
from app.routes.invoices import totals_for

PASSWORD = "fixture-password-1"
TOKEN = "rv-status-token-1234567890"
SIGNATURE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
APPROVED = (
    ("Mobile diesel diagnostic: battery testing, starter testing, starter terminal tightening", "labor", 1, 150.0),
    ("Starter motor, Delco Remy 39MT 12V, new", "part", 1, 517.49),
    ("Remove and replace starter (mobile, diesel)", "labor", 2, 175.0),
    ("Clean battery and starter cable terminals (mobile, diesel)", "labor", 0.5, 175.0),
    ("Shop supplies", "misc", 1, 43.75),
    ("Diagnostic fee waived", "discount", 1, -150.0),
)
DIAG = ("NEW WORK (needs approval): Starting circuit diagnosis Nov 30 (0.5 hr, diesel rate)", "labor", 0.5, 175.0)
OPTION_1 = (
    ("OPTIONAL, Option 1 Temporary push-button start: Starter push button switch", "part", 1, 15.43),
    ("OPTIONAL, Option 1 Temporary push-button start: In-line fuse holder", "part", 1, 6.22),
    ("OPTIONAL, Option 1 Temporary push-button start: 14 ga TXL wire, 50 ft", "part", 1, 29.99),
    ("OPTIONAL, Option 1 Temporary push-button start: Butt connectors", "part", 1, 6.10),
    ("OPTIONAL, Option 1 Temporary push-button start: Ring terminals", "part", 1, 3.55),
    ("OPTIONAL, Option 1 Temporary push-button start: Install push button (2.0 hr)", "labor", 2, 175.0),
    ("OPTIONAL, Option 1 Temporary push-button start: Shop supplies (8% of labor)", "misc", 1, 28.0),
)
NO_CHARGE = (
    ("NO CHARGE: Warranty starter swap", "labor", 1, 0.0),
    ("NO CHARGE: Additional starting-circuit diagnosis", "labor", 1, 0.0),
    ("NO CHARGE: 50A circuit breaker installed", "misc", 1, 0.0),
    ("NO CHARGE: Both rear start relays replaced", "misc", 1, 0.0),
)
STATEMENTS = """How the $1,100.00 was agreed: approved starter job $1,046.35, plus the Nov 30 starting-circuit diagnosis $87.50, less a $33.85 courtesy adjustment.
I authorized the work on this invoice, and the starter work is done.
These were at no charge to me: warranty starter swap, the extra Nov 28 diagnosis, the 50A circuit breaker and both rear start relays.
$1,100.00 is the full amount I owe for this work.
At my request the shop installs my own push-button as a temporary get-by. There is no warranty on it."""


def money(text: str) -> list[str]:
    return re.findall(r"\$[\d,]+\.\d\d", text)


class CustomerLinkTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = override
        self.read_only = app.state.read_only
        app.state.read_only = False
        self.store_patch = patch.object(store, "SessionLocal", self.Session)
        self.store_patch.start()
        store.clear_cache()
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            c = Customer(first_name="Pat", last_name="Sample", phone="+16025550199")
            db.add(c)
            db.flush()
            v = Vehicle(customer_id=c.id, year=2001, make="Damon", model="Escaper")
            db.add(v)
            db.flush()
            ro = RepairOrder(customer_id=c.id, vehicle_id=v.id, status="in_progress", public_token=TOKEN,
                             concern="No crank, no start")
            db.add(ro)
            db.flush()
            self.ro_id = ro.id
            self.ids = {}
            for group, approval in ((APPROVED, "approved"), ((DIAG,), "pending"), (OPTION_1, "pending"), (NO_CHARGE, "pending")):
                for d, kind, qty, price in group:
                    li = LineItem(repair_order_id=ro.id, description=d, item_type=kind, quantity=qty, unit_price=price,
                                  approval=approval, taxable=(kind == "part"))
                    db.add(li)
                    db.flush()
                    self.ids[d] = li.id
            db.add(RoAttachment(repair_order_id=ro.id, filename="starter.jpg", content_type="image/jpeg", size=3,
                                data=b"abc", visibility="customer", uploaded_by="owner"))
            db.commit()
        self.customer = TestClient(app, follow_redirects=False)  # no cookies: what the customer's phone has

    def tearDown(self):
        self.store_patch.stop()
        store.clear_cache()
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    # ── The estimate on the status page (James's link before the invoice) ──

    def test_status_page_lists_every_item_with_its_price_and_the_right_totals(self):
        r = self.customer.get(f"/status/{TOKEN}")
        self.assertEqual(r.status_code, 200)
        page = r.text
        for d, _, qty, price in APPROVED + (DIAG,) + OPTION_1:
            self.assertIn(d.split(": ", 1)[-1][:30], page)
        self.assertIn("$1,046.35", page)  # approved starter job, with $47.61 tax
        self.assertIn("8 items to approve or decline", page)  # diag + the 7 push-button lines; $0 lines aren't asked
        self.assertEqual(page.count("No charge"), 4)
        # waiting total: 87.50 + 444.93 (option 1 with its own tax) = 532.43
        self.assertIn("$532.43", page)

    def test_status_page_never_shows_null_or_none(self):
        page = self.customer.get(f"/status/{TOKEN}").text
        visible = re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", page, flags=re.S)
        for word in ("null", "None", "undefined", "nan"):
            self.assertNotRegex(visible, rf"\b{word}\b")

    def test_approve_button_comes_before_the_photos(self):
        page = self.customer.get(f"/status/{TOKEN}").text
        self.assertIn('id="review-approve"', page)
        self.assertLess(page.index('id="review-approve"'), page.index("Photo from your repair"))

    def test_link_preview_tags_carry_no_prices_or_names(self):
        page = self.customer.get(f"/status/{TOKEN}").text
        tags = " ".join(re.findall(r'<meta property="og:[^>]+>', page))
        self.assertIn("og:title", tags)
        self.assertNotIn("$", tags)
        self.assertNotIn("Sample", tags)

    def test_text_count_matches_the_page_count(self):
        with self.Session() as db:
            ro = db.get(RepairOrder, self.ro_id)
            text = line_changes.message(ro)
        self.assertIn("8 items need your OK", text)

    def test_approval_page_asks_nothing_about_no_charge_lines_and_records_them_approved(self):
        page = self.customer.get(f"/sign/ro/{TOKEN}").text
        for d, *_ in NO_CHARGE:
            self.assertNotIn(f'name="line_{self.ids[d]}"', page)
        self.assertEqual(page.count("No charge to you. Nothing to approve."), 4)
        form = {f"line_{self.ids[d]}": "declined" for d, *_ in OPTION_1}
        form[f"line_{self.ids[DIAG[0]]}"] = "approved"
        form.update({"signature_data": SIGNATURE, "approved_by": "Pat Sample", "agree_terms": "yes"})
        self.customer.post(f"/sign/ro/{TOKEN}", data=form)
        with self.Session() as db:
            got = {li.description: li.approval for li in db.query(LineItem).filter(LineItem.repair_order_id == self.ro_id)}
        for d, *_ in NO_CHARGE:
            self.assertEqual(got[d], "approved")
        self.assertEqual(got[DIAG[0]], "approved")
        self.assertEqual(got[OPTION_1[0][0]], "declined")

    def test_optional_option_lines_group_as_options(self):
        self.assertEqual(approval_options.group_of("OPTIONAL, Option 2 Ignition switch: switch"), "2")
        self.assertIsNone(approval_options.group_of("OPTIONAL: brake flush"))
        self.assertIsNone(approval_options.group_of("optional wiper blades"))

    # ── Invoice 1030 at $1,100 with the sign-off ──

    def make_invoice(self, statements=STATEMENTS):
        with self.Session() as db:
            for li in db.query(LineItem).filter(LineItem.repair_order_id == self.ro_id):
                if li.description in dict((d, 1) for d, *_ in NO_CHARGE) or li.description == DIAG[0]:
                    li.approval = "approved"
                elif li.description.startswith("OPTIONAL, Option 1"):
                    li.approval = "declined"
            db.add(LineItem(repair_order_id=self.ro_id, description="Courtesy adjustment to the agreed $1,100.00",
                            item_type="discount", quantity=1, unit_price=-33.85, approval="approved", taxable=False))
            db.flush()
            ro = db.get(RepairOrder, self.ro_id)
            db.refresh(ro)
            subtotal, rate, tax, total = totals_for([li for li in ro.line_items if li.billable])
            inv = Invoice(repair_order_id=ro.id, subtotal=subtotal, tax_rate=rate, tax_amount=tax, total=total, status="sent")
            db.add(inv)
            db.flush()
            if statements:
                db.add(InvoiceSignoff(invoice_id=inv.id, reference="1030", statements=statements,
                                      receipt_note="Push-button start: customer's own part, no warranty.", created_by="owner"))
            db.commit()
            return inv.id, total

    def test_agreed_invoice_comes_to_exactly_1100(self):
        _, total = self.make_invoice()
        self.assertEqual(total, 1100.00)

    def test_status_page_leads_with_invoice_1030_and_its_total(self):
        iid, _ = self.make_invoice()
        page = self.customer.get(f"/status/{TOKEN}").text
        self.assertIn("Invoice 1030", page)
        self.assertIn('id="status-sign-invoice"', page)
        self.assertRegex(page, r'id="status-invoice-total"[^>]*>\$1,100\.00<')
        self.assertRegex(page, r'id="status-invoice-balance"[^>]*>\$1,100\.00<')
        self.assertNotIn('id="estimate-summary"', page)  # nothing left to approve, so no second, different total
        self.assertLess(page.index('id="invoice-summary"'), page.index("Photo from your repair"))

    def test_invoice_page_shows_each_line_no_charge_items_and_1100(self):
        iid, _ = self.make_invoice()
        r = self.customer.get(f"/sign/invoice/{iid}?token={TOKEN}")
        self.assertEqual(r.status_code, 200)
        page = r.text
        for d, *_ in APPROVED + (DIAG,) + NO_CHARGE:
            self.assertIn(d, page)
        for d, *_ in OPTION_1:
            self.assertNotIn(d, page)  # declined: never on the bill
        self.assertEqual(page.count(">No charge<"), 4)
        self.assertIn("-$33.85", page)
        self.assertRegex(page, r'id="inv-subtotal">\$1,052\.39<')
        self.assertRegex(page, r'id="inv-tax">\$47\.61<')
        self.assertRegex(page, r'id="inv-total">\$1,100\.00<')
        self.assertRegex(page, r'id="inv-balance">\$1,100\.00<')
        self.assertIn("no warranty on it", page)
        self.assertIn('name="agree"', page)
        visible = re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", page, flags=re.S)
        self.assertNotRegex(visible, r"\b(null|None|undefined)\b")

    def test_signing_needs_the_box_and_saves_time_ip_device_and_what_was_signed(self):
        iid, _ = self.make_invoice()
        url = f"/sign/invoice/{iid}?token={TOKEN}"
        r = self.customer.post(url, data={"signature_data": SIGNATURE, "approved_by": "Pat Sample"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("tick the box", r.text)
        with self.Session() as db:
            self.assertIsNone(db.query(InvoiceSignoff).one().signed_at)
        r = self.customer.post(url, data={"signature_data": SIGNATURE, "approved_by": "Pat Sample", "agree": "yes"},
                               headers={"x-forwarded-for": "203.0.113.7", "user-agent": "Mozilla/5.0 (Linux; Android 10) Chrome/157"})
        self.assertEqual(r.status_code, 303)
        with self.Session() as db:
            s = db.query(InvoiceSignoff).one()
            self.assertEqual(s.signed_name, "Pat Sample")
            self.assertEqual(s.signed_ip, "203.0.113.7")
            self.assertIn("Android 10", s.signed_user_agent)
            self.assertEqual(s.signed_total, 1100.00)
            self.assertEqual(s.signed_statements, STATEMENTS)
            self.assertIsNotNone(s.signed_at)
            self.assertIn("signed the Invoice 1030 sign-off", db.get(RepairOrder, self.ro_id).tech_notes)
            self.assertEqual(db.get(Invoice, iid).status, "sent")  # signing never marks it paid
        page = self.customer.get(url).text
        self.assertIn("Signed by Pat Sample", page)
        self.assertNotIn('id="sign-form"', page)
        pdf = self.customer.get(f"/sign/invoice/{iid}/signed.pdf?token={TOKEN}")
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b"%PDF"))
        # a second signature never replaces the first
        self.customer.post(url, data={"signature_data": SIGNATURE, "approved_by": "Someone Else", "agree": "yes"})
        with self.Session() as db:
            self.assertEqual(db.query(InvoiceSignoff).one().signed_name, "Pat Sample")

    def test_receipt_only_once_paid_in_full(self):
        iid, _ = self.make_invoice()
        self.assertEqual(self.customer.get(f"/sign/invoice/{iid}/receipt.pdf?token={TOKEN}").status_code, 404)
        with self.Session() as db:
            db.add(Payment(invoice_id=iid, amount=600.0, method="zelle", reference="part"))
            db.commit()
        self.assertEqual(self.customer.get(f"/sign/invoice/{iid}/receipt.pdf?token={TOKEN}").status_code, 404)
        with self.Session() as db:
            db.add(Payment(invoice_id=iid, amount=500.0, method="zelle", reference="rest"))
            db.get(Invoice, iid).status = "paid"
            db.commit()
        page = self.customer.get(f"/sign/invoice/{iid}?token={TOKEN}").text
        self.assertIn('id="receipt-pdf"', page)
        self.assertRegex(page, r'id="inv-balance">\$0\.00<')
        status = self.customer.get(f"/status/{TOKEN}").text
        self.assertIn('id="status-receipt"', status)
        pdf = self.customer.get(f"/sign/invoice/{iid}/receipt.pdf?token={TOKEN}")
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b"%PDF"))
        self.assertIn(b"1,100.00", pdf.content)

    def test_paid_invoice_with_unsigned_sign_off_can_still_be_signed(self):
        iid, _ = self.make_invoice()
        with self.Session() as db:
            db.add(Payment(invoice_id=iid, amount=1100.0, method="zelle"))
            db.get(Invoice, iid).status = "paid"
            db.commit()
        self.assertIn('id="sign-form"', self.customer.get(f"/sign/invoice/{iid}?token={TOKEN}").text)

    def test_wrong_token_and_pdf_before_signing_are_not_found(self):
        iid, _ = self.make_invoice()
        self.assertEqual(self.customer.get(f"/sign/invoice/{iid}?token=wrong-token-123456789").status_code, 404)
        self.assertEqual(self.customer.get(f"/sign/invoice/{iid}/signed.pdf?token={TOKEN}").status_code, 404)

    def test_plain_invoice_without_sign_off_signs_as_before(self):
        iid, _ = self.make_invoice(statements=None)
        page = self.customer.get(f"/sign/invoice/{iid}?token={TOKEN}").text
        self.assertNotIn('name="agree"', page)
        self.assertIn(f"Invoice #{iid}", page)
        self.customer.post(f"/sign/invoice/{iid}?token={TOKEN}", data={"signature_data": SIGNATURE, "approved_by": "Pat"})
        with self.Session() as db:
            self.assertEqual(db.get(Invoice, iid).customer_approved_by, "Pat")

    def test_owner_writes_the_sign_off_and_it_locks_once_signed(self):
        iid, _ = self.make_invoice(statements=None)
        staff = TestClient(app, follow_redirects=False)
        staff.post("/login", data={"username": "owner", "password": PASSWORD})
        self.assertIn('id="customer-signoff"', staff.get(f"/invoices/{iid}").text)
        r = staff.post(f"/invoices/{iid}/signoff", data={"reference": "1030", "statements": STATEMENTS, "receipt_note": ""})
        self.assertEqual(r.headers["location"], f"/invoices/{iid}?signoff=saved")
        self.customer.post(f"/sign/invoice/{iid}?token={TOKEN}",
                           data={"signature_data": SIGNATURE, "approved_by": "Pat Sample", "agree": "yes"})
        r = staff.post(f"/invoices/{iid}/signoff", data={"reference": "9999", "statements": "changed"})
        self.assertEqual(r.headers["location"], f"/invoices/{iid}?signoff=already-signed")
        with self.Session() as db:
            s = db.query(InvoiceSignoff).one()
            self.assertEqual((s.reference, s.statements), ("1030", STATEMENTS))
        self.assertIn("IP testclient", staff.get(f"/invoices/{iid}").text)


if __name__ == "__main__":
    unittest.main()

    # ── The customer link and the estimate card together: one bill, no $0.00 rows, no double supplies row ──

    def test_free_work_reads_no_charge_after_the_invoice_too(self):
        self.make_invoice()
        page = self.customer.get(f"/status/{TOKEN}").text
        bill = page[page.index('id="bill"'):]
        bill = bill[:bill.index("</table>")]
        self.assertNotIn("$0.00", bill)
        self.assertEqual(bill.count("No charge"), 4)

    def test_typed_supplies_line_is_not_repeated_as_a_sum_row(self):
        page = self.customer.get(f"/status/{TOKEN}").text
        rec = page[page.index('id="recommended"'):]
        rec = rec[:rec.index("</table>")]
        self.assertEqual(rec.count("$28.00"), 1)
        self.assertIn("$444.93", rec)
        self.assertNotIn(", Option 1", rec)
