"""The Developer section: one menu entry, tabs, Health, failed texts on Needs you, and the gate for other shops."""
import os
import unittest
from unittest import mock

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import notifications, system_health
from app.auth import hash_password
from app.database import Base, get_db
from app.dispatch_model import DispatchItem, DispatchOutbound
from app.main import app
from app.models import User

PASSWORD = "fixture-password-1"
TASKS = {"IMPERIAL_TASKS_ENABLED": "true"}


class DeveloperSectionTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = override
        self.read_only, app.state.read_only = app.state.read_only, False
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            db.add(User(id=2, username="desk", password_hash=hash_password(PASSWORD), role="office"))
            db.add(User(id=3, username="wrench", password_hash=hash_password(PASSWORD), role="tech"))
            db.add(DispatchItem(id=7, quo_conversation_id="c7", customer_phone="+16025550100", contact_name="Pat Sample",
                                summary="Asked when the Tacoma will be ready", last_message_id="m7"))
            db.add_all([
                DispatchOutbound(id=11, dedupe_key="dashboard:7:m7", kind="dashboard_reply", item_id=7, status="failed"),
                DispatchOutbound(id=12, dedupe_key="reply:7:m8", kind="customer", item_id=7, status="sent"),
                DispatchOutbound(id=13, dedupe_key="alert:1:m9", kind="owner_nudge", status="failed"),
            ])
            db.commit()
        notifications._count_cache.clear()

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        app.state.read_only = self.read_only
        self.engine.dispose()

    def login(self, name):
        client = TestClient(app, follow_redirects=False)
        client.post("/login", data={"username": name, "password": PASSWORD})
        return client

    # ── One menu entry, tabs on every page ───────────────────────────────────

    def test_one_developer_link_and_tabs_on_each_page(self):
        owner = self.login("owner")
        with mock.patch.dict(os.environ, TASKS):
            first = owner.get("/developer")
            self.assertEqual(first.status_code, 303)
            self.assertTrue(first.headers["location"].startswith("/"))
            for path in ("/changes", "/problems", "/suggestions", "/developer/health", "/developer/access"):
                page = owner.get(path)
                self.assertEqual(page.status_code, 200, path)
                for href in ("/changes", "/problems", "/suggestions", "/developer/health", "/developer/access"):
                    self.assertIn(f'href="{href}"', page.text, f"{href} tab missing on {path}")
                self.assertIn('href="/developer"', page.text)
            home = owner.get("/dashboard").text
        # The old separate menu links are gone; Report a problem stays.
        self.assertNotIn(">Alert Center<", home)
        self.assertIn("Report a problem", home)
        # Home no longer carries developer status.
        self.assertNotIn("All systems working", home)
        self.assertNotIn("Development work", home)

    def test_staff_cannot_open_developer_pages(self):
        desk = self.login("desk")
        with mock.patch.dict(os.environ, TASKS):
            for path in ("/developer", "/developer/health", "/developer/access", "/changes", "/problems"):
                self.assertIn(desk.get(path).status_code, (403, 404), path)
            self.assertNotIn('href="/developer"', desk.get("/dashboard").text)

    def test_health_lists_failing_checks_first_with_what_to_do(self):
        owner = self.login("owner")
        fake = {"ok": False, "problems": ["Customer text sends"], "checks": [
            {"name": "Nightly backup", "ok": True, "detail": "Last good copy Dec 7."},
            {"name": "Customer text sends", "ok": False, "detail": "1 reply didn't send.", "fix": "Open Needs you."},
        ]}
        with mock.patch.object(system_health, "report", return_value=fake):
            page = owner.get("/developer/health").text
        self.assertLess(page.index("Customer text sends"), page.index("Nightly backup"))

    # ── Failed customer texts land in Needs you ──────────────────────────────

    def test_failed_customer_text_shows_in_needs_you_until_handled(self):
        desk = self.login("desk")
        inbox = desk.get("/dashboard/inbox").text
        self.assertIn('id="texts-not-sent"', inbox)
        self.assertIn("Pat Sample", inbox)
        self.assertIn("/dashboard/inbox?reply=7", inbox)
        self.assertIn("/dashboard/send-failures/11/handled", inbox)
        # Only the failed customer reply: the sent one and the owner alert stay out.
        self.assertNotIn("/dashboard/send-failures/12/handled", inbox)
        self.assertNotIn("/dashboard/send-failures/13/handled", inbox)
        bell = desk.get("/notifications").text
        self.assertIn("Texting", bell)
        done = desk.post("/dashboard/send-failures/11/handled")
        self.assertEqual(done.status_code, 303)
        self.assertNotIn('id="texts-not-sent"', desk.get("/dashboard/inbox").text)

    def test_tech_cannot_mark_a_send_failure_handled(self):
        self.assertEqual(self.login("wrench").post("/dashboard/send-failures/11/handled").status_code, 403)

    # ── Every login can report a problem ─────────────────────────────────────

    def test_staff_can_send_a_problem_report(self):
        with mock.patch.dict(os.environ, TASKS):
            for name in ("desk", "wrench"):
                sent = self.login(name).post("/problems", data={"page": "/my-day", "comment": f"{name} says the clock sticks"},
                                             headers={"Accept": "application/json"})
                self.assertEqual(sent.status_code, 200, name)
            listing = self.login("owner").get("/problems").text
        self.assertIn("desk says the clock sticks", listing)
        self.assertIn("wrench says the clock sticks", listing)

    # ── Other shops (DEV_SECTION=off) ────────────────────────────────────────

    def test_other_shops_get_whats_new_and_report_a_problem_only(self):
        with mock.patch.dict(os.environ, dict(TASKS, DEV_SECTION="off")):
            owner = self.login("owner")
            for path in ("/developer", "/developer/health", "/developer/access", "/changes", "/problems", "/suggestions"):
                self.assertEqual(owner.get(path).status_code, 404, path)
            home = owner.get("/dashboard").text
            self.assertNotIn('href="/developer"', home)
            self.assertIn('href="/whats-new"', home)
            self.assertIn("Report a problem", home)
            self.assertEqual(owner.get("/whats-new").status_code, 200)
            self.assertEqual(owner.post("/problems", data={"page": "/dashboard", "comment": "Totals look off"},
                                        headers={"Accept": "application/json"}).status_code, 200)


if __name__ == "__main__":
    unittest.main()
