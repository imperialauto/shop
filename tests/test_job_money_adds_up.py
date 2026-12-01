"""Common-sense money checks across one job, start to finish. Made-up data, private database, no live services.

The click-through tests prove the buttons work. These prove the numbers make sense: what the customer approves is
what the deposit is half of, a declined line never sneaks back in, and the invoice, the deposit and the balance all
agree with each other."""
from unittest.mock import patch

from test_agent_api import _Setup

from app import customer_file, deposit_requests, job_deposits
from app.dispatch_model import DispatchItem
from app.models import Customer, Invoice, JobDeposit, LineItem, Payment, RepairOrder, Vehicle

SIGNATURE = "data:image/png;base64,iVBORw0KGgo="
TAX = 0.092


def thread(path, phone):
    return {"messages": [{"id": "AC9", "direction": "OUTBOUND"}]}, None


class JobMoneyAddsUp(_Setup):
    def setUp(self):
        super().setUp()
        with self.Session() as db:
            db.add(Customer(id=1, first_name="Pat", last_name="Sample", phone="(602) 555-0100"))
            db.add(Vehicle(id=1, customer_id=1, year=2016, make="Ford", model="Focus"))
            db.add(RepairOrder(id=5, customer_id=1, vehicle_id=1, status="waiting_approval", public_token="t" * 40))
            db.add_all([
                LineItem(repair_order_id=5, description="Clutch labor", item_type="labor", quantity=1, unit_price=349,
                         approval="pending"),
                LineItem(repair_order_id=5, description="Clutch kit", item_type="part", quantity=1, unit_price=100,
                         approval="pending"),
                LineItem(repair_order_id=5, description="Flywheel", item_type="part", quantity=1, unit_price=200,
                         approval="pending"),
            ])
            db.commit()
            self.lines = [li.id for li in db.query(LineItem).order_by(LineItem.id)]
        self.owner = self.sign_in("owner")

    def customer_answers(self, *choices):
        form = {"signature_data": SIGNATURE, "approved_by": "Pat"}
        form.update({f"line_{i}": c for i, c in zip(self.lines, choices)})
        with patch.object(deposit_requests, "enabled", lambda: True), patch.object(customer_file, "_bridge", thread):
            self.assertEqual(self.client.post("/sign/ro/" + "t" * 40, data=form).status_code, 200)

    def job(self):
        with self.Session() as db:
            ro = db.get(RepairOrder, 5)
            return job_deposits.summary(ro)

    def deposit_text(self):
        with self.Session() as db:
            return db.query(DispatchItem).filter(DispatchItem.quo_conversation_id == "DEP5").one().draft_reply

    def test_the_approval_page_shows_every_line_at_its_real_price(self):
        page = self.client.get("/sign/ro/" + "t" * 40).text
        for amount in ("349.00", "100.00", "200.00"):
            self.assertIn(f'data-amount="{amount}"', page)
        # parts are taxed on the page, labor isn't, so the page's running total is built the same way as ours
        self.assertEqual(page.count('data-taxable="1"'), 2)  # the two parts, and not the labor

    def test_declined_line_stays_out_of_the_deposit_the_job_and_the_invoice(self):
        self.customer_answers("approved", "approved", "declined")
        expected_total = round(349 + 100 + 100 * TAX, 2)  # 458.20, the $200 flywheel was declined
        expected_deposit = round(expected_total / 2, 2)   # 229.10

        # 1. The deposit text asks for half of what they approved, and says what that total is.
        text = self.deposit_text()
        self.assertIn(f"${expected_deposit:.2f} deposit, half of the ${expected_total:.2f} total", text)
        self.assertNotIn("200", text)

        # 2. The job page agrees with the text.
        job = self.job()
        self.assertEqual((job["job_total"], job["deposit_due"]), (expected_total, expected_deposit))
        self.assertEqual((job["paid"], job["short"], job["left_on_job"]), (0, expected_deposit, expected_total))

        # 3. Recording exactly that deposit leaves nothing short and the other half left.
        response = self.owner.post("/ro/5/deposits", data={"amount": f"{expected_deposit:.2f}", "method": "zelle",
                                                             "reference": "ZL-1", "paid_on": ""})
        self.assertIn("deposit=recorded", response.headers["location"])
        job = self.job()
        self.assertEqual((job["short"], job["left_on_job"], job["overpaid"]), (0, expected_deposit, 0))

        # 4. The invoice is the same total, tax is only on the approved part, and the deposit is already on it.
        self.assertEqual(self.owner.post("/invoices/create/5").status_code, 302)
        with self.Session() as db:
            invoice = db.query(Invoice).one()
            descriptions = [li.description for li in db.get(RepairOrder, 5).line_items if li.approval != "declined"]
            self.assertNotIn("Flywheel", descriptions)
            self.assertEqual(round(invoice.subtotal, 2), 449.00)
            self.assertEqual(round(invoice.tax_amount, 2), 9.20)
            self.assertEqual(round(invoice.total, 2), expected_total)
            self.assertEqual(round(invoice.subtotal + invoice.tax_amount, 2), round(invoice.total, 2))
            self.assertEqual(round(invoice.paid_total, 2), expected_deposit)
            self.assertEqual(round(invoice.balance, 2), round(expected_total - expected_deposit, 2))
            self.assertEqual(db.query(Payment).count(), 1)  # the deposit counted once, not twice

    def test_everything_approved_counts_every_line_once(self):
        self.customer_answers("approved", "approved", "approved")
        expected_total = round(649 + 300 * TAX, 2)  # 676.60
        self.assertIn(f"half of the ${expected_total:.2f} total", self.deposit_text())
        self.assertEqual(self.job()["job_total"], expected_total)
        self.assertEqual(self.job()["deposit_due"], round(expected_total / 2, 2))

    def test_everything_declined_asks_for_no_money(self):
        self.customer_answers("declined", "declined", "declined")
        with self.Session() as db:
            self.assertEqual(db.query(DispatchItem).filter(DispatchItem.quo_conversation_id == "DEP5").count(), 0)
        job = self.job()
        self.assertEqual((job["job_total"], job["deposit_due"]), (0, 0))

    def test_a_deposit_bigger_than_the_job_is_refused(self):
        self.customer_answers("approved", "declined", "declined")  # $349 labor only
        response = self.owner.post("/ro/5/deposits", data={"amount": "500", "method": "zelle", "reference": "",
                                                             "paid_on": ""})
        self.assertIn("deposit_error=", response.headers["location"])
        with self.Session() as db:
            self.assertEqual(db.query(JobDeposit).count(), 0)

    def test_declining_after_the_deposit_shows_the_overpayment_instead_of_hiding_it(self):
        self.customer_answers("approved", "approved", "approved")
        self.owner.post("/ro/5/deposits", data={"amount": "338.30", "method": "zelle", "reference": "",
                                                "paid_on": ""})
        with self.Session() as db:
            for li in db.query(LineItem).filter(LineItem.description != "Clutch kit"):
                li.approval = "declined"
            db.commit()
        job = self.job()
        self.assertEqual(job["job_total"], 109.20)          # only the $100 part plus tax is left
        self.assertEqual(job["left_on_job"], 0)              # never a negative balance
        self.assertEqual(round(job["paid"] - job["job_total"], 2), 229.10)  # and the extra isn't lost


class LaborRatesFollowTheJob(_Setup):
    """The rate on an estimate comes from the kind of job, never from what the AI suggests in dollars."""

    def test_diesel_shop_and_mobile_hours_price_at_their_own_rates(self):
        from app.routes.estimate_gen import apply_shop_rates
        for kind, rate in (("diesel", 175.0), ("mobile", 165.0), ("shop", 150.0)):
            data = apply_shop_rates({"rate_type": kind, "labor_hours": 2, "labor_rate": 99, "parts_low": 40,
                                     "parts_high": 60})
            self.assertEqual((data["labor_rate"], data["labor_total"]), (rate, rate * 2), kind)
            self.assertEqual((data["total_low"], data["total_high"]), (rate * 2 + 40, rate * 2 + 60), kind)

    def test_nonsense_from_the_ai_falls_back_to_the_shop_rate_not_zero(self):
        from app.routes.estimate_gen import apply_shop_rates
        data = apply_shop_rates({"rate_type": "free", "labor_hours": -3, "parts_low": 80, "parts_high": 20})
        self.assertEqual((data["rate_type"], data["labor_hours"], data["labor_total"]), ("shop", 0.0, 0.0))
        self.assertEqual(data["parts_high"], 80)  # the high end is never below the low end

    def test_a_diesel_request_from_the_website_names_the_diesel_rate(self):
        from app import estimate_prefill
        self.assertEqual(estimate_prefill.rate_kind("diesel", "onsite"), "diesel")
        self.assertEqual(estimate_prefill.rate_kind("auto-repair", "onsite"), "mobile")
        self.assertEqual(estimate_prefill.rate_kind("auto-repair", "shop"), "shop")
