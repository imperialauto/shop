"""One-tap Add to estimate from a Needs attention inspection item.
Synthetic data, private in-memory database, no live services."""
import unittest

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Communication, Customer, Invoice, LineItem, RepairOrder, RoInspectionItem, User, Vehicle

PASSWORD = "fixture-password-1"


class AddToEstimateTests(unittest.TestCase):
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
            for uid, name, role in ((1, "owner", "owner"), (2, "crew", "tech"), (3, "desk", "office")):
                db.add(User(id=uid, username=name, password_hash=hash_password(PASSWORD), role=role))
            customer = Customer(id=1, first_name="Pat", last_name="Sample", phone="+16025550108")
            car = Vehicle(id=1, customer=customer, year=2016, make="Ford", model="Focus")
            truck = Vehicle(id=2, customer=customer, year=2008, make="Ford", model="F-250", engine="6.4L Power Stroke diesel")
            db.add_all([customer, car, truck,
                        RepairOrder(id=8, customer=customer, vehicle=car, status="in_progress", concern="x", public_token="t8"),
                        RepairOrder(id=9, customer=customer, vehicle=truck, status="in_progress", concern="y", public_token="t9")])
            db.add_all([
                RoInspectionItem(id=1, repair_order_id=8, area="Brakes", condition="now", note="Front pads at 2mm", recorded_by="crew"),
                RoInspectionItem(id=2, repair_order_id=8, area="Filters", condition="watch", note="Cabin filter dirty", recorded_by="crew"),
                RoInspectionItem(id=3, repair_order_id=8, area="Exhaust", condition="now", note=None, recorded_by="crew"),
                RoInspectionItem(id=4, repair_order_id=9, area="Belts and hoses", condition="now", note="Upper hose soft", recorded_by="crew"),
            ])
            db.commit()
        self.owner, self.tech, self.office = (self.login(n) for n in ("owner", "crew", "desk"))

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def login(self, username):
        client = TestClient(app, follow_redirects=False)
        client.post("/login", data={"username": username, "password": PASSWORD})
        return client

    def lines(self, ro_id):
        with self.Session() as db:
            return [(li.description, li.item_type, li.quantity, li.unit_price, li.approval)
                    for li in db.query(LineItem).filter(LineItem.repair_order_id == ro_id, ~LineItem.description.ilike("shop supplies%"))
                    .order_by(LineItem.id)]

    def test_job_page_shows_button_only_for_needs_attention(self):
        page = self.owner.get("/ro/8").text
        block = page.split('id="needs-attention"')[1].split("</ul>")[0]
        self.assertIn("/ro/8/inspection/1/add-to-estimate", block)
        self.assertIn("/ro/8/inspection/3/add-to-estimate", block)
        self.assertNotIn("/inspection/2/", block)  # Keep an eye on it: no button
        self.assertIn("Front pads at 2mm", block)
        self.assertNotIn('id="needs-attention"', self.tech.get("/ro/8").text)

    def test_one_tap_adds_draft_labor_line_with_note(self):
        res = self.owner.post("/ro/8/inspection/1/add-to-estimate")
        self.assertEqual(res.status_code, 303)
        self.assertIn("ins_added=", res.headers["location"])
        self.assertEqual(self.lines(8), [("Brakes: Front pads at 2mm", "labor", 1.0, 150.0, None)])
        page = self.owner.get(res.headers["location"]).text
        self.assertIn("Added: Brakes: Front pads at 2mm, 1 hr at $150.00/hr", page)
        self.assertIn("On the estimate", page)
        self.assertIn("/edit-line-item/", page)

    def test_no_note_uses_area_name(self):
        self.office.post("/ro/8/inspection/3/add-to-estimate")
        self.assertEqual(self.lines(8), [("Exhaust (from inspection)", "labor", 1.0, 150.0, None)])

    def test_second_tap_does_not_duplicate(self):
        self.owner.post("/ro/8/inspection/1/add-to-estimate")
        res = self.owner.post("/ro/8/inspection/1/add-to-estimate")
        self.assertIn("ins_dup=1", res.headers["location"])
        self.assertEqual(len(self.lines(8)), 1)

    def test_diesel_vehicle_gets_diesel_rate(self):
        self.owner.post("/ro/9/inspection/4/add-to-estimate")
        self.assertEqual(self.lines(9), [("Belts and hoses: Upper hose soft", "labor", 1.0, 175.0, None)])

    def test_job_already_at_mobile_rate_keeps_mobile_rate(self):
        with self.Session() as db:
            db.add(LineItem(repair_order_id=8, description="Alternator R&R", item_type="labor", quantity=2, unit_price=165.0))
            db.commit()
        self.owner.post("/ro/8/inspection/1/add-to-estimate")
        self.assertEqual(self.lines(8)[-1], ("Brakes: Front pads at 2mm", "labor", 1.0, 165.0, None))

    def test_watch_item_and_other_jobs_item_refused(self):
        res = self.owner.post("/ro/8/inspection/2/add-to-estimate")
        self.assertIn("ins_error=condition", res.headers["location"])
        res = self.owner.post("/ro/8/inspection/4/add-to-estimate")
        self.assertIn("ins_error=gone", res.headers["location"])
        self.assertEqual(self.lines(8), [])

    def test_tech_cannot_add(self):
        res = self.tech.post("/ro/8/inspection/1/add-to-estimate")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.lines(8), [])

    def test_sent_invoice_blocks(self):
        with self.Session() as db:
            db.add(Invoice(repair_order_id=8, status="sent", total=0))
            db.commit()
        res = self.owner.post("/ro/8/inspection/1/add-to-estimate")
        self.assertIn("ins_error=invoiced", res.headers["location"])
        self.assertEqual(self.lines(8), [])

    def test_texts_nobody(self):
        self.owner.post("/ro/8/inspection/1/add-to-estimate")
        with self.Session() as db:
            self.assertEqual(db.query(Communication).count(), 0)


if __name__ == "__main__":
    unittest.main()
