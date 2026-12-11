"""Julie's guided tips: only an office login sees them, each lesson ticks off only on the real action, they stay
off until the staff_guide table exists, she can turn them off, and only the owner can turn them back on.
Made-up people in a private database; nothing is texted."""
import json
import os
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import business_settings, customer_file, database, staff_guide
from app.auth import hash_password
from app.database import Base, get_db
from app.dispatch_model import DispatchOutbound
from app.main import app
from app.models import Customer, LineItem, RepairOrder, User, Vehicle
from app.permissions import allowed

PASSWORD = "fixture-password-1"


def state_of(page: str):
    found = re.search(r'<script type="application/json" id="sg-state">(.*?)</script>', page, re.S)
    return json.loads(found.group(1)) if found else None


class StaffGuideTests(unittest.TestCase):
    def setUp(self, with_table=True):
        staff_guide._ready.clear()
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        tables = [t for name, t in Base.metadata.tables.items() if with_table or name != staff_guide.TABLE]
        Base.metadata.create_all(self.engine, tables=tables)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = override
        self.read_only = app.state.read_only
        app.state.read_only = False
        # The page's Guide reads its own short session, like the bell: point it at this database.
        p = patch.object(database, "SessionLocal", self.Session)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(customer_file, "_bridge", lambda *a, **k: (None, "not_connected"))
        p.start()
        self.addCleanup(p.stop)
        with self.Session() as db:
            db.add(User(id=1, username="admin", full_name="J", password_hash=hash_password(PASSWORD), role="owner"))
            db.add(User(id=2, username="rico", full_name="Rico", password_hash=hash_password(PASSWORD), role="tech"))
            db.add(User(id=3, username="julie", full_name="Julie", password_hash=hash_password(PASSWORD), role="office"))
            db.add(User(id=4, username="ana", full_name="Ana", password_hash=hash_password(PASSWORD), role="admin"))
            db.add(Customer(id=1, first_name="Dana", last_name="Fixture", phone="+16025550111"))
            db.add(Vehicle(id=1, customer_id=1, year=2008, make="Volvo", model="S80"))
            db.add(RepairOrder(id=23, customer_id=1, vehicle_id=1, status="estimate", public_token="tok23",
                               concern="Brakes grind"))
            db.add(LineItem(repair_order_id=23, description="Front brake pads and rotors", quantity=1, unit_price=419))
            db.commit()
        self.julie = self.sign_in("julie")

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()
        staff_guide._ready.clear()

    def sign_in(self, username):
        client = TestClient(app, follow_redirects=False)
        response = client.post("/login", data={"username": username, "password": PASSWORD})
        self.assertEqual(response.status_code, 302, response.text[:300])
        return client

    def done(self):
        with self.Session() as db:
            row = db.get(staff_guide.StaffGuide, 3)
            return sorted((row.done or "").split(",")) if row and row.done else []

    # ---------------------------------------------------------------- who sees it

    def test_only_office_sees_the_guide(self):
        page = self.julie.get("/dashboard").text
        self.assertIn("Guide · 0 of 5 done", page)
        self.assertIn('id="sg-panel"', page)
        self.assertIn("/static/staff-guide.js", page)
        self.assertEqual(state_of(page), {"done": [], "count": 0, "total": 5})
        data = json.loads(re.search(r'id="sg-data">(.*?)</script>', page, re.S).group(1))
        self.assertEqual([l["key"] for l in data["lessons"]], ["reply", "lookup", "quote", "book", "payment"])
        self.assertTrue(all(len(l["steps"]) == 4 for l in data["lessons"]))
        for name in ("admin", "ana"):
            other = self.sign_in(name).get("/dashboard").text
            self.assertNotIn('id="sg-panel"', other, name)
            self.assertNotIn("staff-guide.js", other, name)
        tech = self.sign_in("rico").get("/my-day").text
        self.assertNotIn('id="sg-panel"', tech)

    def test_off_until_the_table_exists(self):
        self.tearDown()
        self.setUp(with_table=False)
        page = self.julie.get("/dashboard").text
        self.assertNotIn('id="sg-panel"', page)
        self.assertNotIn("Guide ·", page)
        # The real actions still work with no table.
        self.assertEqual(self.julie.get("/customers/1").status_code, 200)
        self.assertEqual(self.julie.get("/invoices/").status_code, 200)
        self.assertEqual(self.julie.post("/settings/guide", data={"on": "0"}).status_code, 409)

    # ---------------------------------------------------------------- lessons tick off on the real action

    def test_browsing_tips_ticks_nothing_off(self):
        for path in ("/dashboard", "/messages", "/ro/23", "/appointments/calendar?ro=23"):
            self.assertEqual(self.julie.get(path).status_code, 200, path)
        self.assertEqual(self.done(), [])

    def test_looking_up_a_customer_ticks_lookup(self):
        self.assertEqual(self.julie.get("/customers/1").status_code, 200)
        self.assertEqual(self.done(), ["lookup"])
        page = self.julie.get("/dashboard").text
        self.assertIn("Guide · 1 of 5 done", page)
        self.assertEqual(state_of(page)["done"], ["lookup"])

    def test_opening_invoices_ticks_payment(self):
        self.assertEqual(self.julie.get("/invoices/").status_code, 200)
        self.assertEqual(self.done(), ["payment"])

    def test_sending_a_reply_ticks_reply_and_queues_one_text(self):
        r = self.julie.post("/dispatch/compose", data={"phone": "+16025550111", "reply_text": "Hi Dana, we can see you Tuesday.",
                                                        "newest_message_id": "AC1", "next": "/customers/1#file"})
        self.assertEqual(r.status_code, 303, r.text[:300])
        self.assertEqual(self.done(), ["reply"])
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).count(), 1)

    def test_texting_the_approval_link_ticks_quote(self):
        # The office sends estimates herself: her press texts the link at once from the shop line.
        thread = lambda *a, **k: ({"messages": [{"id": "AC1", "direction": "INBOUND"}]}, None)
        with patch.object(customer_file, "_bridge", thread):
            r = self.julie.post("/ro/23/request-approval")
        self.assertEqual(r.status_code, 303, r.text[:300])
        self.assertIn("link=sending", r.headers["location"])
        self.assertEqual(self.done(), ["quote"])
        with self.Session() as db:
            ro = db.get(RepairOrder, 23)
            self.assertEqual(ro.status, "waiting_approval")
            self.assertEqual(db.query(DispatchOutbound).count(), 1)

    def test_a_link_that_could_not_go_out_does_not_tick_quote(self):
        r = self.julie.post("/ro/23/request-approval")  # the phone bridge is down in these tests
        self.assertIn("link=unavailable", r.headers["location"])
        self.assertEqual(self.done(), [])

    def test_saving_a_visit_ticks_book(self):
        hours = json.dumps({str(d): ["08:00", "18:00"] for d in range(7)})
        with patch.dict(os.environ, {"SHOP_HOURS_JSON": hours, "SHOP_BUFFER_MINUTES": "60"}):
            business_settings.clear_cache()
            self.addCleanup(business_settings.clear_cache)
            day = datetime.now(timezone.utc).date() + timedelta(days=8)
            while day.weekday() != 1:  # a Tuesday, never a Monday morning
                day += timedelta(days=1)
            start = datetime(day.year, day.month, day.day, 18, 0, tzinfo=timezone.utc)  # 11 AM Phoenix
            # The booking API takes PostgreSQL's advisory lock; stand it in on SQLite, as the calendar tests do.
            raw = self.engine.raw_connection()
            raw.driver_connection.create_function("hashtext", 1, lambda value: 0)
            raw.driver_connection.create_function("pg_advisory_xact_lock", 1, lambda value: None)
            raw.close()
            with patch.object(self.engine.dialect, "name", "postgresql"):
                made = self.julie.post("/appointments/", json={"repair_order_id": 23, "resource_id": "bay 1",
                                                               "starts_at": start.isoformat(),
                                                               "ends_at": (start + timedelta(hours=1)).isoformat(),
                                                               "location": "shop", "travel_minutes": 0})
        self.assertEqual(made.status_code, 201, made.text)
        self.assertEqual(made.json()["status"], "tentative")
        self.assertEqual(self.done(), ["book"])

    def test_a_lesson_counts_once_and_owner_actions_tick_nothing(self):
        self.julie.get("/invoices/")
        self.julie.get("/invoices/")
        self.assertEqual(self.done(), ["payment"])
        owner = self.sign_in("admin")
        owner.get("/customers/1")
        with self.Session() as db:
            self.assertIsNone(db.get(staff_guide.StaffGuide, 1))

    def test_all_five_done(self):
        self.julie.get("/customers/1")
        self.julie.get("/invoices/")
        with patch.object(customer_file, "_bridge", lambda *a, **k: ({"messages": [{"id": "AC1", "direction": "INBOUND"}]}, None)):
            self.julie.post("/ro/23/request-approval")
        self.julie.post("/dispatch/compose", data={"phone": "+16025550111", "reply_text": "On it.",
                                                    "newest_message_id": "AC2", "next": "/dashboard"})
        with self.Session() as db:
            self.assertTrue(staff_guide.mark_done(db, db.get(User, 3), "book"))
        page = self.julie.get("/dashboard").text
        self.assertIn("Guide · 5 of 5 done", page)
        self.assertIn("All five done", page)

    # ---------------------------------------------------------------- turning tips off and back on

    def test_julie_turns_tips_off_and_owner_turns_them_back_on(self):
        r = self.julie.post("/settings/guide", data={"on": "0", "next": "/messages"})
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/messages")
        page = self.julie.get("/dashboard").text
        self.assertNotIn('id="sg-panel"', page)
        self.assertNotIn("Guide ·", page)

        owner = self.sign_in("admin")
        settings = owner.get("/settings").text
        self.assertIn('action="/settings/users/3/guide"', settings)
        self.assertIn("Tips off · 0/5 · Turn back on", settings)
        self.assertNotIn('action="/settings/users/2/guide"', settings)  # techs get no switch
        r = owner.post("/settings/users/3/guide", data={"on": "1"})
        self.assertEqual(r.status_code, 303)
        self.assertIn("user_saved=tips_on", r.headers["location"])
        self.assertIn("Guide · 0 of 5 done", self.julie.get("/dashboard").text)

    def test_only_the_owner_can_switch_someone_elses_tips(self):
        self.assertEqual(self.julie.post("/settings/users/3/guide", data={"on": "1"}).status_code, 403)
        self.assertEqual(self.sign_in("ana").post("/settings/users/3/guide", data={"on": "0"}).status_code, 403)
        self.assertEqual(self.sign_in("rico").post("/settings/guide", data={"on": "0"}).status_code, 403)
        self.assertEqual(self.sign_in("ana").post("/settings/guide", data={"on": "0"}).status_code, 403)
        r = self.sign_in("admin").post("/settings/users/2/guide", data={"on": "1"})
        self.assertIn("user_error=tips_unavailable", r.headers["location"])
        self.assertFalse(allowed("tech", "POST", "/settings/guide"))
        self.assertTrue(allowed("office", "POST", "/settings/guide"))
        self.assertFalse(allowed("office", "POST", "/settings/users/3/guide"))

    def test_next_page_stays_on_this_site(self):
        r = self.julie.post("/settings/guide", data={"on": "0", "next": "https://example.com/x"})
        self.assertEqual(r.headers["location"], "/dashboard")


if __name__ == "__main__":
    unittest.main()
