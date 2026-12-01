"""Real-job money checks: does the math come out the way a person at the counter would expect?

These don't just click buttons. Each one walks a job the way the shop runs it and checks the dollars at
every step against figures worked out by hand: what the estimate comes to, what the customer approved,
what the deposit leaves, what the invoice says, and that a paid job drops off Money owed.
Made-up data, private database, nothing contacts anyone."""
import json
import re
import unittest

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import business_settings, money_owed
from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Customer, Invoice, LineItem, RepairOrder, User, Vehicle

PASSWORD = "fixture-password-1"
SIGNATURE = "data:image/png;base64,iVBORw0KGgo="
TOKEN = "real-job-token"


def money(text):
    return float(text.replace(",", ""))


class RealJobMoney(unittest.TestCase):
    """One brake job from estimate to pickup. Figures worked out by hand:

    Pads (part) $120, front brake labor 2 h x $150 = $300, rotors (part) $180, rotor labor $150.
    Shop supplies are on at 8% of labor with no cap. The customer okays pads and brake labor and turns
    down the rotors and their labor. So the bill is $300 labor + $120 pads + $24 supplies (8% of $300)
    = $444, plus 9.2% tax on the $120 of parts = $11.04, for $455.04. Half down is $227.52."""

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
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            business_settings.save(db, "shop_supplies_rules", {"on": True, "rate": 0.08, "cap": None}, "test")
            customer = Customer(first_name="Pat", last_name="Sample", phone="+16025550100")
            db.add(customer)
            db.flush()
            vehicle = Vehicle(customer_id=customer.id, year=2016, make="Ford", model="Focus")
            db.add(vehicle)
            db.flush()
            order = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status="diagnosing",
                                concern="Brakes grinding", public_token=TOKEN)
            db.add(order)
            db.commit()
            self.job = order.id
        business_settings.clear_cache()
        self.owner = TestClient(app, follow_redirects=False)
        self.owner.post("/login", data={"username": "owner", "password": PASSWORD})
        self.customer = TestClient(app, follow_redirects=False)

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        business_settings.clear_cache()
        self.engine.dispose()

    # helpers ---------------------------------------------------------------------------------
    def add(self, description, kind, price, qty=1):
        r = self.owner.post(f"/ro/{self.job}/add-line-item",
                            data={"description": description, "item_type": kind, "quantity": qty, "unit_price": price})
        self.assertIn(r.status_code, (302, 303), r.text[:300])
        self.assertNotIn("line_error", r.headers.get("location", ""))

    def lines(self):
        with self.Session() as db:
            return {li.description: (li.item_type, round(li.total, 2), li.approval)
                    for li in db.query(LineItem).filter(LineItem.repair_order_id == self.job)}

    def supplies(self):
        return [v for k, v in self.lines().items() if k.lower().startswith("shop supplies")]

    def ids(self):
        with self.Session() as db:
            return {li.description: li.id for li in db.query(LineItem).filter(LineItem.repair_order_id == self.job)}

    def write_estimate(self):
        self.add("Front brake pads", "part", 120)
        self.add("Front brake labor", "labor", 150, qty=2)
        self.add("Front rotors", "part", 180)
        self.add("Rotor labor", "labor", 150)

    def customer_decides(self, yes, no):
        self.assertIn("asked=", self.owner.post(f"/ro/{self.job}/request-approval").headers["location"])
        ids = self.ids()
        form = {"approved_by": "Pat", "signature_data": SIGNATURE}
        for name, line_id in ids.items():
            if name in no:
                form[f"line_{line_id}"] = "declined"
            elif name in yes or name.lower().startswith("shop supplies"):
                form[f"line_{line_id}"] = "approved"
        r = self.customer.post(f"/sign/ro/{TOKEN}", data=form)
        self.assertIn(r.status_code, (200, 302, 303), r.text[:300])

    def deposit(self, amount, reference):
        # Paid the day before pickup, as on a real job.
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        yesterday = (datetime.now(ZoneInfo("America/Phoenix")) - timedelta(days=1)).date().isoformat()
        return self.owner.post(f"/ro/{self.job}/deposits",
                               data={"amount": amount, "method": "zelle", "reference": reference, "paid_on": yesterday})

    def invoice(self):
        with self.Session() as db:
            inv = db.query(Invoice).filter(Invoice.repair_order_id == self.job, Invoice.status != "void").one()
            return {"id": inv.id, "subtotal": inv.subtotal, "tax": inv.tax_amount, "total": inv.total,
                    "paid": inv.paid_total, "balance": inv.balance, "status": inv.status}

    def owed_jobs(self):
        with self.Session() as db:
            data = money_owed.rows(db)
            return [r["job_id"] for r in data["invoices"] + data["not_invoiced"]]

    def status(self, target, **extra):
        return self.owner.post(f"/ro/{self.job}/update-status", data={"status": target, **extra})

    # checks ------------------------------------------------------------------------------------
    def test_estimate_total_is_its_lines_plus_tax_on_parts(self):
        """The estimate adds up: lines, 8% supplies on labor, tax only on parts."""
        self.write_estimate()
        # 8% of $450 labor = $36 supplies, added by itself.
        self.assertEqual([round(s[1], 2) for s in self.supplies()], [36.0])
        with self.Session() as db:
            ro = db.get(RepairOrder, self.job)
            from app.routes.invoices import totals_for
            subtotal, _, tax, total = totals_for([li for li in ro.line_items if li.billable])
        self.assertEqual((subtotal, tax, total), (786.0, 27.6, 813.6))  # 120+300+180+150+36; 9.2% of $300 parts

    def test_labor_is_never_taxed_and_parts_always_are(self):
        self.add("Diagnostic", "labor", 150)
        self.add("Battery", "part", 200)
        with self.Session() as db:
            ro = db.get(RepairOrder, self.job)
            from app.routes.invoices import totals_for
            subtotal, rate, tax, total = totals_for([li for li in ro.line_items if li.billable])
        self.assertEqual(rate, 0.092)
        self.assertEqual(tax, 18.4)  # 9.2% of the $200 battery, not of the $150 labor
        self.assertEqual(total, round(subtotal + 18.4, 2))

    def test_part_price_is_billed_exactly_as_typed(self):
        """There is no hidden parts markup: the price typed on the line is the price on the bill."""
        self.add("Alternator", "part", 287.43)
        self.assertEqual(self.lines()["Alternator"][1], 287.43)
        self.add("Belts", "part", 19.99, qty=2)
        self.assertEqual(self.lines()["Belts"][1], 39.98)

    def test_declined_work_drops_off_the_bill_and_supplies_follow_the_labor_kept(self):
        """Approving some lines and declining others: the bill is only what was okayed, and 8%
        supplies come out of the labor that's actually being done."""
        self.write_estimate()
        self.customer_decides(yes={"Front brake pads", "Front brake labor"}, no={"Front rotors", "Rotor labor"})
        lines = self.lines()
        self.assertEqual(lines["Front rotors"][2], "declined")
        self.assertEqual(lines["Rotor labor"][2], "declined")
        with self.Session() as db:
            ro = db.get(RepairOrder, self.job)
            from app.routes.invoices import totals_for
            subtotal, _, tax, total = totals_for([li for li in ro.line_items if li.billable])
        self.assertEqual(tax, 11.04)        # 9.2% of the $120 pads only
        self.assertEqual(subtotal, 444.0)   # $300 labor + $120 pads + $24 supplies (8% of $300)
        self.assertEqual(total, 455.04)

    def test_whole_job_estimate_to_pickup(self):
        """Deposit, invoice, final payment and pickup, with the balance right at every step."""
        self.write_estimate()
        self.customer_decides(yes={"Front brake pads", "Front brake labor"}, no={"Front rotors", "Rotor labor"})

        # No parts get ordered until money is down.
        self.assertEqual(self.status("waiting_parts").status_code, 409)
        # The deposit can't be more than the job comes to.
        self.assertIn("deposit_error=", self.deposit(455.05, "too-much").headers["location"])
        # Half down.
        self.assertIn("deposit=recorded", self.deposit(227.52, "ZL-1").headers["location"])
        with self.Session() as db:
            from app import job_deposits
            summary = job_deposits.summary(db.get(RepairOrder, self.job))
        self.assertEqual((summary["job_total"], summary["paid"], summary["left_on_job"], summary["short"]),
                         (455.04, 227.52, 227.52, 0))
        self.assertEqual(self.status("waiting_parts").status_code, 302)

        # The job page shows the same deposit.
        self.assertIn("$227.52", self.owner.get(f"/ro/{self.job}").text)

        # Work done, invoice made: it shows the deposit as already paid.
        self.assertEqual(self.status("in_progress").status_code, 302)
        self.assertEqual(self.status("complete").status_code, 302)
        self.assertEqual(self.owner.post(f"/invoices/create/{self.job}").status_code, 302)
        inv = self.invoice()
        self.assertEqual((inv["subtotal"], inv["tax"], inv["total"], inv["paid"], inv["balance"]),
                         (444.0, 11.04, 455.04, 227.52, 227.52))
        page = self.owner.get(f"/invoices/{inv['id']}").text
        for figure in ("$455.04", "$227.52", "$11.04"):
            self.assertIn(figure, page)
        self.assertIn(self.job, self.owed_jobs())

        # Can't take more than what's owed.
        over = self.owner.post(f"/invoices/{inv['id']}/add-payment",
                               data={"amount": 227.53, "method": "zelle", "reference": "ZL-2"})
        self.assertIn("error=", over.headers["location"])
        self.assertEqual(self.invoice()["balance"], 227.52)  # the refused payment left no trace

        # Pays the rest at pickup: paid, nothing owed, car gone, off Money owed.
        paid = self.owner.post(f"/invoices/{inv['id']}/add-payment",
                               data={"amount": 227.52, "method": "zelle", "reference": "ZL-2", "picked_up": "on"})
        self.assertNotIn("error=", paid.headers["location"])
        inv = self.invoice()
        self.assertEqual((inv["paid"], inv["balance"], inv["status"]), (455.04, 0, "paid"))
        with self.Session() as db:
            self.assertEqual(db.get(RepairOrder, self.job).status, "delivered")
        self.assertNotIn(self.job, self.owed_jobs())

    def test_finished_job_with_no_invoice_shows_as_owed(self):
        """Work done and approved but nobody made the invoice: it must still show on Money owed."""
        self.write_estimate()
        self.customer_decides(yes={"Front brake pads", "Front brake labor"}, no={"Front rotors", "Rotor labor"})
        self.assertIn("deposit=recorded", self.deposit(227.52, "ZL-1").headers["location"])
        self.status("in_progress")
        self.assertEqual(self.status("complete").status_code, 302)
        with self.Session() as db:
            row = [r for r in money_owed.rows(db)["not_invoiced"] if r["job_id"] == self.job]
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0]["balance"], 227.52)  # $455.04 less the $227.52 deposit

    def test_car_that_leaves_owing_stays_on_money_owed(self):
        """A customer can take the car and pay later, but only once there's an invoice, and the
        balance then stays on Money owed until it's paid."""
        self.write_estimate()
        self.customer_decides(yes={"Front brake pads", "Front brake labor"}, no={"Front rotors", "Rotor labor"})
        self.status("in_progress")
        self.assertEqual(self.status("complete").status_code, 302)
        self.assertEqual(self.status("delivered").status_code, 409)  # no invoice yet: refused
        self.owner.post(f"/invoices/create/{self.job}")
        self.assertEqual(self.status("delivered").status_code, 302)
        with self.Session() as db:
            row = [r for r in money_owed.rows(db)["invoices"] if r["job_id"] == self.job]
        self.assertEqual([r["balance"] for r in row], [455.04])

    def test_everything_declined_means_nothing_owed(self):
        self.write_estimate()
        self.customer_decides(yes=set(), no={"Front brake pads", "Front brake labor", "Front rotors", "Rotor labor"})
        with self.Session() as db:
            from app import job_deposits
            self.assertEqual(job_deposits.job_total(db.get(RepairOrder, self.job)), 0)
        self.assertIn("deposit_error=", self.deposit(50, "nope").headers["location"])

    def test_discount_comes_off_before_tax_and_never_below_zero(self):
        """$50 off a $420 job: the bill drops by $50, tax on the parts doesn't change, and a discount
        bigger than the job is refused."""
        self.add("Front brake pads", "part", 120)
        self.add("Front brake labor", "labor", 150, qty=2)
        from app import discounts
        from app.routes.invoices import totals_for
        with self.Session() as db:
            ro = db.get(RepairOrder, self.job)
            before = totals_for([li for li in ro.line_items if li.billable])
            discounts.add(db, ro, "Loyal customer", 50, "owner")
            db.commit()
        with self.Session() as db:
            ro = db.get(RepairOrder, self.job)
            after = totals_for([li for li in ro.line_items if li.billable])
            self.assertEqual(after[2], before[2])                      # tax still 9.2% of the $120 pads
            self.assertEqual(round(before[0] - after[0], 2), 50.0)      # exactly $50 off
            with self.assertRaises(discounts.DiscountError):
                discounts.add(db, ro, "Too much", 10000, "owner")


if __name__ == "__main__":
    unittest.main()
