"""Website bookings and estimate requests reuse the customer the Quo import already made.

Quo writes placeholder names ("Unknown (0142)", "Testy -"). A website request with the same phone or email
attaches to that customer and fills the placeholder with the typed name; a real name on file is never
changed. Made-up data only; nothing is sent to anyone."""
import json
import os
import unittest
from datetime import datetime, time, timedelta, timezone
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import business_settings, name_finder, quo_import
from app.appointment_model import Appointment, BookingSlot
from app.appointments import PHOENIX
from app.database import Base, get_db
from app.main import app
from app.models import Customer, RepairOrder
from app.routes import public_site as public_routes

ALL_WEEK = json.dumps({str(d): ["08:00", "18:00"] for d in range(7)})
CATALOG = json.dumps({"diagnostic": {"price": 10, "minutes": 60}})


def tomorrow_at(hour: int) -> datetime:
    return datetime.combine(datetime.now(PHOENIX).date() + timedelta(days=2), time(hour), PHOENIX)


class PlaceholderNames(unittest.TestCase):
    def test_what_counts_as_a_placeholder(self):
        for value in ("", None, "-", " Unknown ", "customer", "(0142)", "602-555-0142", "+16025550142"):
            self.assertTrue(name_finder.placeholder(value), value)
        for value in ("Sampleton", "O'Neil", "Lee", "Jo"):
            self.assertFalse(name_finder.placeholder(value), value)


class WebsiteCustomerMatch(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()
        app.dependency_overrides[get_db] = override
        self.read_only = app.state.read_only
        app.state.read_only = False
        public_routes.limiter.seen.clear()
        self.env = patch.dict(os.environ, {"PUBLIC_FORMS_ENABLED": "true", "SHOP_HOURS_JSON": ALL_WEEK,
                                           "SHOP_BUFFER_MINUTES": "0", "PUBLIC_SERVICE_CATALOG": CATALOG,
                                           "PUBLIC_BOOKING_SERVICES": "diagnostic"})
        self.env.start()
        self.settings = patch.object(business_settings, "_load", return_value={})
        self.settings.start()
        business_settings.clear_cache()
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.settings.stop()
        self.env.stop()
        business_settings.clear_cache()
        app.dependency_overrides.pop(get_db, None)
        app.state.read_only = self.read_only

    def quo_customer(self, first="", last="", phone="6025550142", **fields) -> int:
        """Made the way the Quo import makes them, so the placeholders are the real ones."""
        with self.Session() as db:
            customer = quo_import.create(db, {"phone": phone, "first": first, "last": last, "company": None}, "from Quo")
            for key, value in fields.items():
                setattr(customer, key, value)
            db.commit()
            return customer.id

    def postgres_shim(self):
        """Online booking insists on PostgreSQL's advisory lock; stand it in on SQLite."""
        raw = self.engine.raw_connection()
        raw.driver_connection.create_function("hashtext", 1, lambda value: 0)
        raw.driver_connection.create_function("pg_advisory_xact_lock", 1, lambda value: None)
        raw.close()
        return patch.object(self.engine.dialect, "name", "postgresql")

    def book(self, **changes):
        with self.Session() as db:
            slot = BookingSlot(resource_id="bay 1", starts_at=tomorrow_at(10).astimezone(timezone.utc),
                               ends_at=tomorrow_at(11).astimezone(timezone.utc))
            db.add(slot); db.commit()
            slot_id = slot.id
        data = {"service": "diagnostic", "slot_id": str(slot_id), "first_name": "Testy", "last_name": "Sampleton",
                "phone": "(602) 555-0142", "email": "", "contact_method": "text", "year": "2016", "make": "Ford",
                "model": "Focus", "vin": "", "mileage": "98000", "notes": "Made-up test: shudders from a stop."}
        with self.postgres_shim():
            return self.client.post("/site/book", data={**data, **changes}, follow_redirects=False)

    def estimate(self, **changes):
        data = {"first_name": "Testy", "last_name": "Sampleton", "phone": "(602) 555-0142", "email": "",
                "contact_method": "text", "service_line": "diesel", "where": "shop", "year": "2012", "make": "Ford",
                "model": "F-250", "vin": "", "mileage": "182,000",
                "description": "Made-up test: hard start when cold, white smoke for a minute."}
        return self.client.post("/site/estimate", data={**data, **changes}, follow_redirects=False)

    def test_booking_attaches_to_quo_customer_and_fills_the_placeholder_name(self):
        quo_id = self.quo_customer()  # no name in Quo: "Unknown" "(0142)"
        with self.Session() as db:
            before = db.get(Customer, quo_id)
            self.assertEqual((before.first_name, before.last_name), ("Unknown", "(0142)"))
        response = self.book()
        self.assertEqual(response.status_code, 303, response.text)
        with self.Session() as db:
            self.assertEqual(db.query(Customer).count(), 1)  # no second customer
            customer = db.get(Customer, quo_id)
            self.assertEqual((customer.first_name, customer.last_name), ("Testy", "Sampleton"))
            self.assertEqual(customer.name_source, "website")
            self.assertIn('Name filled in from a website booking', customer.notes)
            self.assertIn('was "Unknown (0142)"', customer.notes)
            self.assertEqual(customer.phone, "+16025550142")  # the phone on file is not rewritten
            appointment = db.query(Appointment).one()
            order = db.get(RepairOrder, appointment.repair_order_id)
            self.assertEqual(order.customer_id, quo_id)
            self.assertIn("Matched an existing customer", order.concern)

    def test_first_name_only_from_quo_keeps_first_and_gains_last(self):
        quo_id = self.quo_customer(first="Testy")  # Quo contact "Testy": last name saved as "-"
        self.assertEqual(self.estimate().status_code, 303)
        with self.Session() as db:
            self.assertEqual(db.query(Customer).count(), 1)
            customer = db.get(Customer, quo_id)
            self.assertEqual((customer.first_name, customer.last_name), ("Testy", "Sampleton"))
            self.assertEqual(db.query(RepairOrder).one().customer_id, quo_id)

    def test_customer_placeholder_last_name_and_typed_phone_format(self):
        quo_id = self.quo_customer(first="Testy", last="Customer")
        self.assertEqual(self.estimate(phone="+1 602.555.0142").status_code, 303)
        with self.Session() as db:
            self.assertEqual(db.query(Customer).count(), 1)
            self.assertEqual(db.get(Customer, quo_id).last_name, "Sampleton")

    def test_email_match_any_case_attaches_and_fills(self):
        quo_id = self.quo_customer(phone="6235550100", email="Testy.S@Example.com")
        self.assertEqual(self.estimate(email="testy.s@example.COM").status_code, 303)
        with self.Session() as db:
            self.assertEqual(db.query(Customer).count(), 1)
            customer = db.get(Customer, quo_id)
            self.assertEqual((customer.first_name, customer.last_name), ("Testy", "Sampleton"))
            self.assertEqual(customer.phone, "+16235550100")
            self.assertEqual(db.query(RepairOrder).one().customer_id, quo_id)

    def test_real_different_name_on_the_same_phone_is_never_overwritten(self):
        with self.Session() as db:
            db.add(Customer(first_name="Pat", last_name="Jones", phone="(602) 555-0142", name_source="staff"))
            db.commit()
        other_first = self.quo_customer(first="Mike", phone="6025550142")  # "Mike -": a different real first name
        self.assertEqual(self.book().status_code, 303)
        with self.Session() as db:
            self.assertEqual(db.query(Customer).count(), 3)  # a record of their own
            pat = db.query(Customer).filter_by(first_name="Pat").one()
            self.assertEqual((pat.last_name, pat.name_source), ("Jones", "staff"))
            mike = db.get(Customer, other_first)
            self.assertEqual((mike.first_name, mike.last_name), ("Mike", "-"))
            new = db.query(Customer).filter_by(last_name="Sampleton").one()
            self.assertEqual(db.query(RepairOrder).one().customer_id, new.id)

    def test_same_last_name_match_still_reuses_and_keeps_the_name(self):
        with self.Session() as db:
            db.add(Customer(first_name="Testa", last_name="Sampleton", phone="+16025550142"))
            db.commit()
        self.assertEqual(self.estimate().status_code, 303)
        with self.Session() as db:
            self.assertEqual(db.query(Customer).count(), 1)
            customer = db.query(Customer).one()
            self.assertEqual((customer.first_name, customer.last_name), ("Testa", "Sampleton"))
            self.assertIsNone(customer.name_source)


if __name__ == "__main__":
    unittest.main()
