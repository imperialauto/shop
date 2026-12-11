"""Inspection follow-up: earlier "Keep an eye on it" / "Needs attention" items come back at the car's next visit.
Synthetic data, private database."""
import unittest
from datetime import datetime, timedelta, timezone

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import inspection_followup
from app.appointment_model import Appointment
from app.auth import hash_password
from app.database import Base, get_db
from app.dispatch_model import DispatchAudit, DispatchOutbound
from app.main import app
from app.models import Communication, Customer, LineItem, RepairOrder, RoInspectionItem, User, Vehicle

PASSWORD = "fixture-password-1"
OLD = datetime(2026, 9, 1, 15, 0)
NEW = datetime(2026, 11, 20, 15, 0)


class InspectionFollowupTests(unittest.TestCase):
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
            customer = Customer(first_name="Testa", last_name="Example", phone="+16025550188")
            car = Vehicle(id=1, customer=customer, year=2014, make="Testmake", model="Fixture")
            other_car = Vehicle(id=2, customer=customer, year=2010, make="Othermake", model="Fixture")
            old = RepairOrder(id=10, customer=customer, vehicle=car, status="delivered", concern="oil change",
                              public_token="fu-10", created_at=OLD)
            new = RepairOrder(id=11, customer=customer, vehicle=car, status="intake", concern="noise",
                              public_token="fu-11", created_at=NEW)
            other = RepairOrder(id=12, customer=customer, vehicle=other_car, status="intake", concern="x",
                                public_token="fu-12", created_at=NEW)
            db.add_all([customer, car, other_car, old, new, other])
            for iid, area, cond, note in ((1, "Brakes", "watch", "Front pads at 4 mm"),
                                          (2, "Tires and tread", "now", "Cords showing on right rear"),
                                          (3, "Battery and charging", "good", None),
                                          (4, "Belts and hoses", "watch", None)):
                db.add(RoInspectionItem(id=iid, repair_order_id=10, area=area, condition=cond, note=note,
                                        recorded_by="crew", created_at=OLD))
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

    def carried(self, ro_id=11):
        with self.Session() as db:
            return [(f["area"], f["condition"]) for f in inspection_followup.for_job(db, db.get(RepairOrder, ro_id))]

    def test_watch_and_now_items_come_back_on_the_cars_next_job_worst_first(self):
        self.assertEqual(self.carried(), [("Tires and tread", "now"), ("Brakes", "watch"), ("Belts and hoses", "watch")])

    def test_only_the_same_car_and_not_on_the_job_that_recorded_them(self):
        self.assertEqual(self.carried(12), [])
        with self.Session() as db:
            old = db.get(RepairOrder, 10)
            old.status = "in_progress"
            db.commit()
        self.assertEqual(self.carried(10), [])

    def test_closed_job_shows_nothing(self):
        with self.Session() as db:
            db.get(RepairOrder, 11).status = "delivered"
            db.commit()
        self.assertEqual(self.carried(), [])

    def test_rechecking_the_area_on_a_later_job_takes_it_off(self):
        with self.Session() as db:
            db.add(RoInspectionItem(repair_order_id=11, area="Brakes", condition="good", recorded_by="crew"))
            db.commit()
        self.assertNotIn("Brakes", [a for a, _ in self.carried()])

    def test_still_bad_on_the_new_job_is_the_new_jobs_own_reading_not_a_carry(self):
        with self.Session() as db:
            db.add(RoInspectionItem(repair_order_id=11, area="tires and  tread", condition="now", recorded_by="crew"))
            db.commit()
        self.assertNotIn("Tires and tread", [a for a, _ in self.carried()])

    def test_newest_earlier_reading_wins(self):
        with self.Session() as db:
            mid = RepairOrder(id=13, customer_id=1, vehicle_id=1, status="delivered", public_token="fu-13",
                              created_at=OLD + timedelta(days=30))
            db.add(mid)
            db.add(RoInspectionItem(repair_order_id=13, area="Battery and charging", condition="watch",
                                    note="Tested weak", recorded_by="crew"))
            db.add(RoInspectionItem(repair_order_id=13, area="Belts and hoses", condition="good", recorded_by="crew"))
            db.commit()
        carried = self.carried()
        self.assertIn(("Battery and charging", "watch"), carried)
        self.assertNotIn("Belts and hoses", [a for a, _ in carried])

    def test_on_an_estimate_with_the_inspection_wording_takes_it_off_but_declined_does_not(self):
        with self.Session() as db:
            db.add(LineItem(repair_order_id=11, description="Brakes: Front pads at 4 mm", item_type="labor",
                            quantity=1, unit_price=0, approval="pending"))
            db.add(LineItem(repair_order_id=11, description="Tires and tread: Cords showing", item_type="labor",
                            quantity=1, unit_price=0, approval="declined"))
            db.commit()
        carried = [a for a, _ in self.carried()]
        self.assertNotIn("Brakes", carried)
        self.assertIn("Tires and tread", carried)

    def test_job_page_shows_card_with_buttons_and_texts_nobody(self):
        html = self.office.get("/ro/11").text
        self.assertIn('id="earlier-inspection"', html)
        self.assertIn("Cords showing on right rear", html)
        self.assertIn('data-estimate="Tires and tread: Cords showing on right rear"', html)
        self.assertIn("/ro/11/earlier-inspection/2/remove", html)
        self.assertNotIn('id="earlier-inspection"', self.office.get("/ro/12").text)
        with self.Session() as db:
            self.assertEqual(db.query(Communication).count(), 0)
            self.assertEqual(db.query(DispatchOutbound).count(), 0)

    def test_tech_sees_items_and_re_check_but_not_remove(self):
        html = self.tech.get("/ro/11").text
        self.assertIn('data-recheck="Brakes"', html)
        self.assertNotIn("/earlier-inspection/1/remove", html)
        self.assertEqual(self.tech.post("/ro/11/earlier-inspection/1/remove").status_code, 403)

    def test_office_removes_one_with_an_audit_row_and_nothing_else_changes(self):
        response = self.office.post("/ro/11/earlier-inspection/1/remove")
        self.assertEqual(response.status_code, 303)
        self.assertNotIn("Brakes", [a for a, _ in self.carried()])
        with self.Session() as db:
            self.assertEqual(db.query(RoInspectionItem).count(), 4)
            audit = db.query(DispatchAudit).filter_by(action=inspection_followup.DISMISSED).one()
            self.assertEqual(audit.actor, "desk")
            self.assertEqual(db.get(RepairOrder, 10).status, "delivered")

    def test_remove_refuses_an_item_not_on_this_cars_list(self):
        self.assertEqual(self.office.post("/ro/12/earlier-inspection/1/remove").status_code, 404)
        self.assertEqual(self.office.post("/ro/11/earlier-inspection/3/remove").status_code, 404)

    def test_calendar_row_counts_items_to_re_check(self):
        start = datetime.now(timezone.utc) + timedelta(days=1)
        with self.Session() as db:
            db.add(Appointment(repair_order_id=11, resource_id="bay 1", starts_at=start,
                               ends_at=start + timedelta(hours=1), status="tentative", location="shop"))
            db.add(Appointment(repair_order_id=12, resource_id="bay 2", starts_at=start,
                               ends_at=start + timedelta(hours=1), status="tentative", location="shop"))
            db.commit()
            from app import calendar_view
            sections = calendar_view.calendar_sections(db, datetime.now(timezone.utc), True, True)
        rows = {r["job_id"]: r for day in sections["upcoming"] for r in day["rows"]}
        self.assertEqual(rows[11]["earlier_items"], 3)
        self.assertEqual(rows[12]["earlier_items"], 0)


if __name__ == "__main__":
    unittest.main()
