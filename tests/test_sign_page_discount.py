"""The approval page's running total counts a shop discount the way the bill does, and shows add-ons
without the shop's OPTIONAL prefix (found Dec 5 on the customer link test copy: the bill said $220.00,
the approval page $238.80). Made-up data only; nothing texts anyone."""
import re
import unittest

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import app
from app.models import Customer, LineItem, RepairOrder, Vehicle


class _DiscountJob(unittest.TestCase):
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
            c = Customer(first_name="Casey", last_name="Sample", phone="+16025550100")
            db.add(c)
            db.flush()
            v = Vehicle(customer_id=c.id, year=2014, make="Audi", model="Q5")
            db.add(v)
            db.flush()
            ro = RepairOrder(customer_id=c.id, vehicle_id=v.id, status="waiting_approval", public_token="disc-token-1234")
            db.add(ro)
            db.flush()
            db.add_all([
                LineItem(repair_order_id=ro.id, description="Oil change", item_type="labor", quantity=1,
                         unit_price=79.99, approval="approved"),
                LineItem(repair_order_id=ro.id, description="Multi-point inspection", item_type="labor", quantity=1,
                         unit_price=158.81, approval="approved"),
                LineItem(repair_order_id=ro.id, description="Inspection discount", item_type="discount", quantity=1,
                         unit_price=-18.80, taxable=False),
                LineItem(repair_order_id=ro.id, description="OPTIONAL: Engine air filter", item_type="part",
                         quantity=1, unit_price=50.01, approval="pending"),
            ])
            db.commit()
        self.client = TestClient(app, follow_redirects=False)

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()


class SignPageDiscountTests(_DiscountJob):
    def test_discount_counts_and_shows(self):
        page = self.client.get("/sign/ro/disc-token-1234").text
        self.assertIn("Inspection discount", page)
        # Starting total: 79.99 + 158.81 - 18.80 + the pending filter 50.01 + 4.60 tax = 274.61
        self.assertRegex(page, r'id="approved-total">\$274\.61<')
        self.assertIn("var fixed = 220.00", page)

    def test_no_optional_prefix_for_the_customer(self):
        page = self.client.get("/sign/ro/disc-token-1234").text
        rows = re.findall(r'<td class="td-desc">\s*([^<]+?)\s*<', page)
        self.assertIn("Engine air filter", rows)
        self.assertNotIn("OPTIONAL:", " ".join(rows))
        self.assertIn("Optional · Part", page)

    def test_status_page_approved_so_far_matches_the_bill(self):
        from app import customer_estimate
        with self.Session() as db:
            ro = db.query(RepairOrder).filter_by(public_token="disc-token-1234").one()
            est = customer_estimate.summary(ro)
        self.assertEqual(est["approved_total"], 220.00)  # 79.99 + 158.81 - 18.80, not 238.80
        self.assertEqual(est["to_answer_total"], 54.61)  # filter 50.01 + 4.60 tax


if __name__ == "__main__":
    unittest.main()


class SignPageJobsWithSuppliesTests(_DiscountJob):
    """After #324 (approve a job as a whole): a job's labor still moves the shop supplies line, a shop discount
    still shows, and job names never show in brackets to the customer."""

    def setUp(self):
        super().setUp()
        from app import shop_supplies
        with self.Session() as db:
            ro = db.query(RepairOrder).filter_by(public_token="disc-token-1234").one()
            db.add_all([
                LineItem(repair_order_id=ro.id, description="[Front brakes] Brake pads", item_type="part", quantity=1,
                         unit_price=100.00, approval="pending"),
                LineItem(repair_order_id=ro.id, description="[Front brakes] Replace front pads", item_type="labor",
                         quantity=1, unit_price=150.00, approval="pending"),
                LineItem(repair_order_id=ro.id, description="Shop supplies (8% of labor)", item_type="misc", quantity=1,
                         unit_price=12.00, approval="pending"),
            ])
            db.commit()
            supplies = db.query(LineItem).filter_by(description="Shop supplies (8% of labor)").one()
            self.supplies_auto = shop_supplies.is_auto(supplies)

    def test_job_radio_carries_its_labor_for_supplies(self):
        page = self.client.get("/sign/ro/disc-token-1234").text
        self.assertIn('data-labor-amount="150.00" required> Approve job', page)
        self.assertIn("Inspection discount", page)
        rows = " ".join(re.findall(r'<td class="td-desc">\s*([^<]+?)\s*<', page))
        self.assertIn("Brake pads", rows)
        self.assertNotIn("[Front brakes]", rows)
        if self.supplies_auto:
            self.assertIn('id="supplies-amt"', page)
