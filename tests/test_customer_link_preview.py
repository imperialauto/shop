"""Michaela's link (job 14, Dec 5): what Jae flagged before it went to her, checked as outcomes.

1. The bill groups lines by job (parts, labor and supplies together), the rest under "Other work".
2. Staff preview reads as the customer will once the approval text goes out: unsent lines count as waiting,
   so approved + waiting adds up to the total, and the approval page shows every job. Nothing is saved.
3. A visit that already passed isn't "Booked", and an engine saved as "None" doesn't show.
4. The shop's own notes ("Note: ..."), the "OPTION 2 (...)" label and working notes in removed lines stay off
   the customer's pages.
Made-up data, private database. Nothing texts anyone."""
import json
import re
from datetime import datetime, timedelta, timezone

from test_agent_api import _Setup

from app.appointment_model import Appointment
from app.models import Customer, JobDeposit, LineItem, RepairOrder, Vehicle

TOKEN = "michaela-like-token-" + "m" * 30


def amount(page, attr):
    found = re.search(rf'{attr}="([\d.]+)"', page)
    return float(found.group(1)) if found else None


def dollars(text):
    return float(text.replace("$", "").replace(",", ""))


class Preview(_Setup):
    def setUp(self):
        super().setUp()
        past = datetime.now(timezone.utc) - timedelta(days=3)
        with self.Session() as db:
            db.add(Customer(id=1, first_name="Michaela", last_name="-", phone="(480) 555-0199"))
            db.add(Vehicle(id=1, customer_id=1, year=2005, make="Cadillac", model="Escalade", engine="None"))
            db.add(RepairOrder(id=14, customer_id=1, vehicle_id=1, status="waiting_parts", public_token=TOKEN,
                               removed_since_approval=json.dumps([{
                                   "description": "Duralast front shocks (confirm truck is not Autoride electronic before ordering)",
                                   "total": 73.39, "was": "approved"}])))
            L = lambda **k: LineItem(repair_order_id=14, **k)
            db.add_all([
                L(id=140, description="OPTION 2 (Detroit Axle kit, in place of the 6 OPTION 1 lines): 10-piece front end kit",
                  item_type="part", quantity=1, unit_price=419.71, approval="approved"),
                L(id=117, description="OPTION 1 (AutoZone Duralast parts): upper control arm", item_type="part",
                  quantity=2, unit_price=103.42, approval="declined"),
                L(id=125, description="Labor: replace front lower control arms", item_type="labor", quantity=2.6,
                  unit_price=150, approval="pending"),
                L(id=202, description="[Air ride delete] Arnott C-2666 coil spring conversion kit", item_type="part",
                  quantity=1, unit_price=547.94, approval=None),
                L(id=241, description="[Air ride delete] Labor: install rear coil springs", item_type="labor",
                  quantity=0.8, unit_price=150, approval=None),
                L(id=243, description="[Air ride delete] Shop supplies (8% of labor)", item_type="misc",
                  quantity=1, unit_price=9.6, taxable=False, approval=None),
                L(id=136, description="[Oil pan gasket] Oil pan gasket", item_type="part", quantity=1,
                  unit_price=54.84, approval="pending"),
                L(id=137, description="[Oil pan gasket] Labor: replace oil pan gasket", item_type="labor",
                  quantity=3.6, unit_price=150, approval="pending"),
                L(id=135, description="Note: labor overlap deducted. Suspension ALLDATA book 7.9 hr, billed 5.7 hr.",
                  item_type="misc", quantity=1, unit_price=0, approval="pending"),
                L(id=141, description="Updated quote: each job's parts and labor are approved or declined together.",
                  item_type="misc", quantity=1, unit_price=0, approval="pending"),
                L(id=245, description="Inspection credit", item_type="discount", quantity=1, unit_price=-75,
                  taxable=False, approval="approved"),
                L(id=246, description="Suspension inspection (paid Nov 25)", item_type="misc", quantity=1,
                  unit_price=150, taxable=False, approval="approved"),
            ])
            db.add(JobDeposit(repair_order_id=14, amount=150, method="zelle", recorded_by="owner"))
            db.add(Appointment(id=1, repair_order_id=14, resource_id="bay-1", starts_at=past,
                               ends_at=past + timedelta(hours=1), status="confirmed", location="shop"))
            db.commit()
        self.owner = self.sign_in("owner")
        from fastapi.testclient import TestClient
        from app.main import app
        self.public = TestClient(app, follow_redirects=False)

    def approvals(self):
        with self.Session() as db:
            return {li.id: li.approval for li in db.query(LineItem).filter_by(repair_order_id=14)}

    def test_staff_preview_groups_jobs_counts_new_work_and_saves_nothing(self):
        before = self.approvals()
        page = self.owner.get(f"/status/{TOKEN}").text
        self.assertIn("Staff preview", page)
        self.assertIn('data-job="Air ride delete"', page)
        self.assertIn('data-job="Oil pan gasket"', page)
        self.assertIn('data-job="Other work"', page)
        self.assertLess(page.index('data-job="Air ride delete"'), page.index('data-line="202"'))
        self.assertIn("2 jobs and 1 item to approve or decline", page)
        approved = dollars(re.search(r'id="approved-total">([^<]+)<', page).group(1))
        waiting = dollars(re.search(r'id="waiting-total">([^<]+)<', page).group(1))
        self.assertAlmostEqual(approved + waiting, amount(page, "data-total"), places=2)
        self.assertEqual(self.approvals(), before)  # nothing saved
        self.assertIsNone(self.approvals()[202])

    def test_customer_never_sees_shop_notes_option_label_past_visit_or_none(self):
        for client in (self.owner, self.public):
            page = client.get(f"/status/{TOKEN}").text
            self.assertNotIn("labor overlap", page)
            self.assertNotIn("OPTION 2", page)
            self.assertIn("10-piece front end kit", page)
            self.assertNotIn("Booked", page)
            self.assertNotRegex(page, r">\s*None\s*<")
            self.assertIn("Updated quote", page)  # a note written for the customer still shows
        self.assertNotIn("Staff preview", self.public.get(f"/status/{TOKEN}").text)

    def test_future_visit_still_shows(self):
        soon = datetime.now(timezone.utc) + timedelta(days=2)
        with self.Session() as db:
            db.add(Appointment(id=2, repair_order_id=14, resource_id="bay-1", starts_at=soon,
                               ends_at=soon + timedelta(hours=1), status="confirmed", location="shop"))
            db.commit()
        self.assertIn("Booked", self.public.get(f"/status/{TOKEN}").text)

    def test_approval_page_preview_shows_every_job_and_saves_nothing(self):
        before = self.approvals()
        page = self.owner.get(f"/sign/ro/{TOKEN}").text
        self.assertIn('data-job="Air ride delete"', page)
        self.assertIn('data-job="Oil pan gasket"', page)
        self.assertIn("Staff preview", page)
        self.assertNotIn("labor overlap", page)
        self.assertNotIn("confirm truck", page)
        self.assertIn("Duralast front shocks", page)
        self.assertEqual(self.approvals(), before)

    def test_customer_approval_page_before_send_is_unchanged(self):
        page = self.public.get(f"/sign/ro/{TOKEN}").text
        self.assertNotIn("Staff preview", page)
        self.assertNotIn('data-job="Air ride delete"', page)  # not sent to her yet
        self.assertIn('data-job="Oil pan gasket"', page)
        self.assertNotIn("labor overlap", page)

    # Second pass (Dec 5, Jae: "Fix these too"): four display items found on her link once it was live.
    def _second_pass_data(self):
        with self.Session() as db:
            db.add(JobDeposit(repair_order_id=14, amount=890, method="zelle", recorded_by="owner"))  # $1,040 paid
            db.add(LineItem(id=250, repair_order_id=14, approval="approved", item_type="sublet", quantity=1,
                            unit_price=150, taxable=False,
                            description="Sublet: 4-wheel alignment after front end work (budget; outside shop, price set when booked)"))
            gasket, labor = db.get(LineItem, 136), db.get(LineItem, 137)
            gasket.changed_from = json.dumps({"description": "[Oil pan gasket] GM Genuine oil pan gasket 12612350",
                                              "total": 73.78, "approval": "pending"})
            labor.changed_from = json.dumps({"description": "oil pan gasket: labor from shop stock wording",
                                             "total": round(labor.total, 2), "approval": "pending"})
            db.commit()

    def test_status_page_labels_what_is_left_and_prints_commas(self):
        self._second_pass_data()
        for client in (self.owner, self.public):
            page = client.get(f"/status/{TOKEN}").text
            self.assertIn("Left to pay after your deposit", page)
            self.assertNotIn("Estimate total", page)
            self.assertIn("-$1,040.00", page)
            self.assertNotRegex(page, r"\$\d{4}\.\d\d")  # never $1040.00
            total, paid = amount(page, "data-total"), amount(page, "data-paid")
            self.assertEqual(paid, 1040.0)
            self.assertAlmostEqual(amount(page, "data-balance"), round(total - paid, 2), places=2)

    def test_no_deposit_still_says_estimate_total(self):
        with self.Session() as db:
            for d in db.query(JobDeposit).filter_by(repair_order_id=14):
                db.delete(d)
            db.commit()
        self.assertIn("Estimate total", self.public.get(f"/status/{TOKEN}").text)

    def test_shop_aside_on_a_line_stays_off_every_customer_page(self):
        self._second_pass_data()
        pages = [self.owner.get(f"/status/{TOKEN}").text, self.public.get(f"/status/{TOKEN}").text,
                 self.owner.get(f"/sign/ro/{TOKEN}").text]
        for page in pages:
            self.assertIn("4-wheel alignment after front end work", page)
            self.assertNotIn("budget", page)
            self.assertNotIn("price set when booked", page)
        # The estimate PDF too: catch every paragraph it writes.
        from unittest import mock
        import reportlab.platypus as platypus
        written, real = [], platypus.Paragraph
        def spy(text, *a, **k):
            written.append(str(text))
            return real(text, *a, **k)
        with mock.patch.object(platypus, "Paragraph", spy):
            pdf = self.public.get(f"/status/{TOKEN}/bill.pdf")
        self.assertEqual(pdf.status_code, 200)
        pdf_text = " ".join(written)
        self.assertIn("4-wheel alignment after front end work", pdf_text)
        self.assertNotIn("budget", pdf_text)

    def test_approval_page_was_shows_old_price_only_when_price_changed(self):
        self._second_pass_data()
        page = self.owner.get(f"/sign/ro/{TOKEN}").text
        self.assertIn("<strong>Changed</strong>, was $73.78", page)  # the gasket's price moved
        self.assertNotIn("12612350", page)  # but not the shop's old wording
        self.assertNotIn("shop stock", page)
        self.assertEqual(page.count("<strong>Changed</strong>"), 1)  # same-price labor isn't marked
        self.assertIn('-$1,040.00', page)
        self.assertNotRegex(page, r">-?\$\d{4}\.\d\d<")
