"""Inspection readings: tread in 32nds, pad and rotor thickness, battery test. Suggested status, saving from the
job page, and what the customer's status page shows. Synthetic data, private in-memory database, no live services."""
import json
import unittest

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import inspection_measurements as m
from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Customer, RepairOrder, RoInspectionItem, User, Vehicle
from app.routes.ro_evidence import INSPECTION_AREAS

PASSWORD = "fixture-password-1"


class SuggestTests(unittest.TestCase):
    def test_tread(self):
        self.assertEqual(m.suggest({"tread_lf": 2}), "now")
        self.assertEqual(m.suggest({"tread_lf": 4}), "watch")
        self.assertEqual(m.suggest({"tread_lf": 8, "tread_rr": 5}), "good")
        self.assertEqual(m.suggest({"tread_lf": 8, "tread_rr": 1}), "now")  # worst tire wins

    def test_pads_and_rotors(self):
        self.assertEqual(m.suggest({"pad_lf": 3}), "now")
        self.assertEqual(m.suggest({"pad_lf": 5}), "watch")
        self.assertEqual(m.suggest({"pad_lf": 9, "pad_rf": 8.5}), "good")
        self.assertIsNone(m.suggest({"rotor_f": 26}))  # no minimum, nothing to compare
        self.assertEqual(m.suggest({"rotor_f": 26, "rotor_f_min": 26}), "now")
        self.assertEqual(m.suggest({"rotor_f": 26.4, "rotor_f_min": 26}), "watch")
        self.assertEqual(m.suggest({"pad_lf": 9, "rotor_r": 24, "rotor_r_min": 20}), "good")

    def test_battery(self):
        self.assertEqual(m.suggest({"battery_result": "fail"}), "now")
        self.assertEqual(m.suggest({"battery_result": "recharge"}), "watch")
        self.assertEqual(m.suggest({"cca_rated": 650, "cca_tested": 450}), "now")
        self.assertEqual(m.suggest({"cca_rated": 650, "cca_tested": 560}), "watch")
        self.assertEqual(m.suggest({"cca_rated": 650, "cca_tested": 640, "volts": 12.6, "battery_result": "pass"}), "good")
        self.assertEqual(m.suggest({"volts": 12.1}), "watch")
        self.assertIsNone(m.suggest({"cca_rated": 650}))

    def test_semi_battery_area_takes_the_battery_test(self):
        from app.inspection_checklists import DEFAULTS
        semi = next(row for row in DEFAULTS if row["key"] == "semi")
        battery = [item for item in semi["items"] if "atter" in item]
        self.assertTrue(battery)
        for item in battery:
            self.assertEqual(m.fields_for(item), m.BATTERY)

    def test_semi_tires_and_pushrod_stroke(self):
        self.assertEqual(m.suggest({"tread_steer_l": 4}), "now")      # steer tires: 4/32 is the floor
        self.assertEqual(m.suggest({"tread_steer_l": 6}), "watch")
        self.assertEqual(m.suggest({"tread_drive_l": 4, "tread_trailer_r": 8}), "watch")
        self.assertEqual(m.suggest({"tread_trailer_r": 2}), "now")
        self.assertIsNone(m.suggest({"stroke_drive_l": 1.9}))          # no limit, no verdict
        self.assertEqual(m.suggest({"stroke_limit": 2.0, "stroke_drive_l": 2.0}), "now")
        self.assertEqual(m.suggest({"stroke_limit": 2.0, "stroke_drive_l": 1.8}), "watch")
        self.assertEqual(m.suggest({"stroke_limit": 2.5, "stroke_steer_r": 1.5}), "good")
        semi = {"Steer, drive and trailer tires": m.SEMI_TIRES, "Brakes, chambers and slack adjusters": m.SEMI_BRAKES}
        from app.inspection_checklists import DEFAULTS
        items = next(row for row in DEFAULTS if row["key"] == "semi")["items"]
        for area, fields in semi.items():
            self.assertIn(area, items)
            self.assertEqual(m.fields_for(area), fields)
        got = m.parse("Brakes, chambers and slack adjusters", {"m_stroke_limit": "2", "m_stroke_drive_l": "1.75 in"})
        self.assertEqual(got, {"stroke_limit": 2.0, "stroke_drive_l": 1.75})
        lines = m.display("Brakes, chambers and slack adjusters", {"stroke_limit": 2.0, "stroke_drive_l": 2.1})
        self.assertEqual(lines, [{"label": "Left drive brake stroke (longest)", "value": "2.1 in (limit 2 in)", "status": "now"}])
        with self.assertRaises(ValueError):
            m.parse("Brakes, chambers and slack adjusters", {"m_stroke_steer_l": "7"})

    def test_parse_rejects_bad_numbers(self):
        self.assertEqual(m.parse("Tires and tread", {"m_tread_lf": "6", "m_tread_rf": " ", "m_pad_lf": "4"}), {"tread_lf": 6})
        with self.assertRaises(ValueError):
            m.parse("Tires and tread", {"m_tread_lf": "40"})
        with self.assertRaises(ValueError):
            m.parse("Brakes", {"m_pad_lf": "lots"})
        with self.assertRaises(ValueError):
            m.parse("Battery and charging", {"m_battery_result": "maybe"})
        self.assertEqual(m.parse("Filters", {"m_tread_lf": "6"}), {})  # areas without readings take none

    def test_customer_lines(self):
        lines = m.display("Brakes", {"pad_lf": 2.5, "rotor_f": 25.8, "rotor_f_min": 26})
        self.assertEqual([(x["label"], x["value"], x["status"]) for x in lines],
                         [("Left front pad", "2.5 mm", "now"), ("Front rotors", "25.8 mm (minimum 26 mm)", "now")])
        battery = m.display("Battery and charging", {"cca_rated": 650, "cca_tested": 600, "battery_result": "pass"})
        self.assertEqual(battery[0]["value"], "600 CCA of 650 rated")
        self.assertEqual(m.load("not json"), {})


class SaveAndShowTests(unittest.TestCase):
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
            customer = Customer(id=1, first_name="Pat", last_name="Sample", phone="+16025550108")
            vehicle = Vehicle(customer=customer, year=2016, make="Ford", model="Focus")
            db.add_all([customer, vehicle, RepairOrder(id=8, customer=customer, vehicle=vehicle, status="in_progress",
                                                       concern="x", public_token="synthetic-8")])
            db.commit()
        self.owner = TestClient(app, follow_redirects=False)
        self.owner.post("/login", data={"username": "owner", "password": PASSWORD})

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def rows(self):
        with self.Session() as db:
            return {r.area: (r.condition, m.load(r.measurements)) for r in db.query(RoInspectionItem)}

    def test_job_page_has_reading_boxes(self):
        page = self.owner.get("/ro/8").text
        for name in ("m_tread_lf", "m_pad_rr", "m_rotor_f_min", "m_cca_tested", "m_battery_result"):
            self.assertIn(f'name="{name}"', page)
        self.assertIn("Readings say", page)

    def test_readings_alone_pick_the_status_and_a_hand_pick_stands(self):
        areas = list(INSPECTION_AREAS)
        brakes = areas.index("Brakes")
        r = self.owner.post("/ro/8/inspection", data={
            "m_tread_lf": "6", "m_tread_rf": "6", "m_tread_lr": "3", "m_tread_rr": "2",   # no status picked
            f"cond_{brakes}": "good", "m_pad_lf": "2",                                     # tech overrode
            "m_cca_rated": "650",                                                          # battery: not settled
            f"cond_{areas.index('Battery and charging')}": "watch",
        })
        self.assertEqual(r.status_code, 303)
        rows = self.rows()
        self.assertEqual(rows["Tires and tread"], ("now", {"tread_lf": 6, "tread_rf": 6, "tread_lr": 3, "tread_rr": 2}))
        self.assertEqual(rows["Brakes"], ("good", {"pad_lf": 2.0}))
        self.assertEqual(rows["Battery and charging"], ("watch", {"cca_rated": 650}))
        self.assertNotIn("Filters", rows)

    def test_unsettled_readings_without_a_status_are_refused(self):
        r = self.owner.post("/ro/8/inspection", data={"m_cca_rated": "650"})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.rows(), {})

    def test_customer_status_page_shows_readings(self):
        with self.Session() as db:
            db.add(RoInspectionItem(repair_order_id=8, area="Tires and tread", condition="now", recorded_by="owner",
                                    measurements=json.dumps({"tread_lf": 7, "tread_rr": 2})))
            db.add(RoInspectionItem(repair_order_id=8, area="Filters", condition="good", recorded_by="owner"))
            db.commit()
        page = TestClient(app).get("/status/synthetic-8").text
        self.assertIn("Inspection: what we found", page)  # the customer link's findings card, where readings show
        self.assertIn("Left front: ", page)
        self.assertIn("7/32", page)
        self.assertIn("2/32", page)
        self.assertIn("Filters", page)

    def test_saved_readings_refill_the_form(self):
        with self.Session() as db:
            db.add(RoInspectionItem(repair_order_id=8, area="Brakes", condition="watch", recorded_by="owner",
                                    measurements=json.dumps({"pad_lf": 4.5})))
            db.commit()
        page = self.owner.get("/ro/8").text
        self.assertRegex(page, r'name="m_pad_lf"[^>]*value="4.5"')


if __name__ == "__main__":
    unittest.main()
