"""Bottom bar, Messages page, the bell and Estimates. Made-up data only."""
import unittest
from datetime import datetime, timedelta, timezone

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import notifications
from app.auth import hash_password
from app.database import Base, get_db
from app.dispatch_model import DispatchAudit, DispatchItem
from app.main import app
from app.models import Communication, Customer, RepairOrder, User, Vehicle
from app.sending_pause import PAUSED

PASSWORD = "fixture-password-1"
NOW = datetime.now(timezone.utc).replace(tzinfo=None)


class NavMessagesNotificationsTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        with self.Session() as db:
            for uid, role in ((1, "owner"), (2, "office"), (3, "tech")):
                db.add(User(id=uid, username=role, password_hash=hash_password(PASSWORD), role=role))
            ana = Customer(id=10, first_name="Ana", last_name="Fixture", phone="(602) 555-0101")
            ben = Customer(id=11, first_name="Ben", last_name="Sample", phone="(602) 555-0102")
            db.add_all([ana, ben])
            db.add(Vehicle(id=70, customer_id=10, year=2015, make="Honda", model="Civic"))
            db.add(RepairOrder(id=40, customer_id=10, vehicle_id=70, status="in_progress"))
            db.add_all([
                Communication(customer_id=10, channel="sms", direction="inbound", body="Is my car ready?", created_at=NOW - timedelta(minutes=5)),
                Communication(customer_id=11, channel="sms", direction="inbound", body="Thanks again", created_at=NOW - timedelta(hours=3)),
                Communication(customer_id=11, channel="sms", direction="outbound", body="Anytime, Ben", created_at=NOW - timedelta(hours=2)),
                Communication(customer_id=10, channel="email", direction="inbound", body="not a text", created_at=NOW),
            ])
            db.add(DispatchItem(quo_conversation_id="CN1", customer_phone="+16025550101", customer_id=10,
                                summary="Asks if the car is ready", last_message_id="m1", status="routine"))
            db.add(DispatchItem(quo_conversation_id="PICKUP9", customer_phone="+16025550102", customer_id=11,
                                summary="Pickup text to send", last_message_id="m3", status="routine"))
            db.add(DispatchItem(quo_conversation_id="CN2", customer_phone="+16025550199", contact_name="New caller",
                                summary="Wants a brake quote", last_message_id="m2", status="needs_owner"))
            db.commit()

        def override():
            with self.Session() as db:
                yield db
        app.dependency_overrides[get_db] = override
        self.read_only, app.state.read_only = app.state.read_only, False
        notifications._count_cache.clear()

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def sign_in(self, who="owner"):
        client = TestClient(app)
        client.post("/login", data={"username": who, "password": PASSWORD})
        return client

    def test_messages_lists_each_conversation_newest_first(self):
        page = self.sign_in().get("/messages")
        self.assertEqual(page.status_code, 200)
        text = page.text
        self.assertIn("Is my car ready?", text)
        self.assertIn("You:</span> Anytime, Ben", text)  # newest text per customer, ours marked
        self.assertNotIn("Thanks again", text)
        self.assertNotIn("not a text", text)  # email stays in Email
        self.assertIn("New caller", text)  # not a customer yet: from the reply queue
        self.assertLess(text.index("Ana Fixture"), text.index("Ben Sample"))
        self.assertIn('href="/customers/10#file"', text)
        self.assertIn("Job #40", text)

    def test_messages_filters_and_search(self):
        client = self.sign_in()
        needs = client.get("/messages?show=needs").text
        self.assertIn("Ana Fixture", needs)
        self.assertIn("New caller", needs)
        self.assertNotIn("Ben Sample", needs)
        nojob = client.get("/messages?show=nojob").text
        self.assertIn("Ben Sample", nojob)
        self.assertNotIn("Ana Fixture", nojob)
        found = client.get("/messages?q=brake").text
        self.assertIn("New caller", found)
        self.assertNotIn("Ana Fixture", found)
        self.assertIn("Ana Fixture", client.get("/messages?q=%2340").text)

    def test_messages_roles(self):
        self.assertEqual(self.sign_in("office").get("/messages").status_code, 200)
        self.assertEqual(self.sign_in("tech").get("/messages").status_code, 403)
        self.assertEqual(TestClient(app).get("/messages", follow_redirects=False).status_code, 302)

    def test_bottom_bar_has_messages_and_no_alerts_on_home(self):
        with self.Session() as db:
            db.add(DispatchAudit(item_id=None, actor="owner", action=PAUSED, detail="test"))
            db.commit()
        home = self.sign_in().get("/dashboard").text
        bar = home[home.index('class="bottom-nav"'):]
        bar = bar[:bar.index("</nav>")]
        for label in ("Home", "Jobs", "Messages", "More"):
            self.assertIn(label, bar)
        self.assertNotIn("Invoices", bar)
        self.assertNotIn("All texting is stopped", home)  # moved behind the bell
        self.assertIn('href="/notifications"', home)

    def test_bell_lists_clears_and_restores(self):
        with self.Session() as db:
            db.add(DispatchAudit(item_id=None, actor="owner", action=PAUSED, detail="test"))
            db.commit()
        client = self.sign_in()
        page = client.get("/notifications").text
        self.assertIn("All texting is stopped", page)
        with self.Session() as db:
            key = next(i["key"] for i in notifications.collect(db, db.get(User, 1)) if i["kind"] == "Texting")
        done = client.post("/notifications/clear", data={"key": key}, follow_redirects=False)
        self.assertEqual(done.status_code, 303)
        page = client.get("/notifications").text
        self.assertNotIn("All texting is stopped", page)
        self.assertIn("1 cleared", page)
        client.post("/notifications/restore")
        self.assertIn("All texting is stopped", client.get("/notifications").text)
        client.post("/notifications/clear-all")
        self.assertIn("Nothing needs you right now.", client.get("/notifications").text)

    def test_clearing_an_unknown_key_saves_nothing(self):
        client = self.sign_in()
        client.post("/notifications/clear", data={"key": "made-up"})
        with self.Session() as db:
            self.assertEqual(notifications.cleared(db), {})

    def test_bell_roles(self):
        self.assertEqual(self.sign_in("office").get("/notifications").status_code, 200)
        self.assertEqual(self.sign_in("tech").get("/notifications").status_code, 403)
        self.assertEqual(self.sign_in("tech").post("/notifications/clear-all").status_code, 403)

    def test_estimates_opens_jobs_waiting_on_approval(self):
        client = self.sign_in()
        moved = client.get("/estimates/", follow_redirects=False)
        self.assertEqual(moved.status_code, 302)
        self.assertEqual(moved.headers["location"], "/ro/?status=waiting_approval")
        page = client.get("/ro/?status=waiting_approval").text
        self.assertIn("Jobs waiting on the customer", page)


if __name__ == "__main__":
    unittest.main()
