"""Reply sheet: the screen a phone alert for a customer text opens (/dashboard/inbox?reply=<id>).

Synthetic data only; nothing is sent (a reply only reaches DispatchOutbound, the send queue).
Checks outcomes, not just clicks: the right customer and job, money that adds up, the reply
queued once for the right number, and no second reply after someone else answered.
"""
import os
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import fixture_environment  # noqa

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.dispatch_model import DispatchItem, DispatchOutbound
from app.main import app
from app.models import Communication, Customer, Invoice, JobDeposit, LineItem, PartsOrder, Payment, RepairOrder, User, Vehicle
from app.routes.dispatch import queued_replies


class ReplySheetTests(unittest.TestCase):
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
            db.add(User(id=1, username="jae", full_name="Jae Sample", password_hash="x", role="owner"))
            db.add(User(id=2, username="julie", full_name="Julie Sample", password_hash="x", role="office"))
            db.add(User(id=3, username="tech", full_name="Tech Sample", password_hash="x", role="tech"))
            db.add(Customer(id=5, first_name="Testy", last_name="McTest", phone="+16235550101"))
            db.add(Vehicle(id=6, customer_id=5, year=2018, make="Ford", model="F-150"))
            db.add(RepairOrder(id=34, customer_id=5, vehicle_id=6, status="ready", public_token="tok34",
                               concern="TEST ONLY: water pump"))
            db.add_all([
                LineItem(repair_order_id=34, description="Water pump", item_type="labor", quantity=2, unit_price=150,
                         approval="approved"),
                LineItem(repair_order_id=34, description="Thermostat", item_type="labor", quantity=1, unit_price=50,
                         approval="declined"),
            ])
            db.add(JobDeposit(repair_order_id=34, amount=100, method="cash"))
            db.add(PartsOrder(repair_order_id=34, description="Water pump", status="received",
                              received_at=datetime.now(timezone.utc)))
            db.add(Communication(customer_id=5, direction="outbound", body="TEST ONLY: pump is in. - Jae",
                                 created_at=datetime.now(timezone.utc) - timedelta(hours=1)))
            db.add(DispatchItem(id=40, quo_conversation_id="CN40", customer_phone="+16235550101", customer_id=5,
                                status="needs_owner", summary="TEST ONLY: is my truck ready?", vehicle_text="2018 Ford F-150",
                                last_message_id="AC40", approval_reasons='["customer_reply"]'))
            # a new number with no job yet
            db.add(DispatchItem(id=41, quo_conversation_id="CN41", customer_phone="+16235550199", contact_name="Newbie Lead",
                                status="needs_owner", summary="TEST ONLY: do you do brakes?",
                                last_message_id="AC41", approval_reasons='["customer_reply"]'))
            db.commit()
        self.who = 1
        for target in ("app.routes.dispatch.get_current_user", "app.main.get_current_user"):
            login = patch(target, side_effect=lambda request, db: db.get(User, self.who))
            login.start()
            self.addCleanup(login.stop)
        env = patch.dict(os.environ, {"GROQ_API_KEY": "", "REPLY_AI": "off"})
        env.start()
        self.addCleanup(env.stop)
        self.client = TestClient(app)

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def sheet(self, item_id=40):
        page = self.client.get(f"/dashboard/inbox?reply={item_id}")
        self.assertEqual(page.status_code, 200)
        start = page.text.index('<section class="rs"')
        return page.text[start:page.text.index("</section>", start)]

    def send(self, item_id=40, text="TEST ONLY: yes, ready after 4.", message="AC40", decision="approve"):
        return self.client.post(f"/dispatch/{item_id}/decide", follow_redirects=False, headers={"Accept": "application/json"},
                                data={"decision": decision, "expected_message_id": message, "reply_text": text,
                                      "next": f"/dashboard/inbox?reply={item_id}"})

    def test_sheet_shows_the_right_customer_job_and_money(self):
        html = self.sheet()
        self.assertIn("Testy McTest", html)
        self.assertIn("2018 Ford F-150", html)
        self.assertIn('href="/ro/34"', html)
        self.assertIn("Job #34", html)
        # Total is the approved line only (declined thermostat left out); deposit $100 paid; $200 left.
        money = re.findall(r"<small>(Total|Paid|Left to pay)</small><b[^>]*>\$([\d,.]+)</b>", html)
        self.assertEqual(money, [("Total", "300.00"), ("Paid", "100.00"), ("Left to pay", "200.00")])
        self.assertIn("Parts received", html)
        self.assertIn("TEST ONLY: is my truck ready?", html)
        self.assertIn("TEST ONLY: pump is in.", html)  # the earlier shop text, in order
        self.assertLess(html.index("TEST ONLY: pump is in."), html.index("TEST ONLY: is my truck ready?"))
        self.assertIn('data-insert="', html)
        self.assertIn('/status/tok34"', html)  # Job link is this job's customer link
        self.assertIn('name="offer_snap"', html)
        self.assertIn("Send to Testy", html)
        self.assertIn('/appointments/calendar?ro=34#picker', html)
        self.assertIn('value="AC40"', html)  # Send is tied to the text on screen
        self.assertNotIn("Start job", html)

    def test_invoice_balance_wins_over_the_estimate(self):
        with self.Session() as db:
            invoice = Invoice(repair_order_id=34, total=327.6, status="sent")
            db.add(invoice)
            db.flush()
            db.add(Payment(invoice_id=invoice.id, amount=100.0, method="card"))
            db.commit()
        money = re.findall(r"<small>(?:Total|Paid|Left to pay)</small><b[^>]*>\$([\d,.]+)</b>", self.sheet())
        self.assertEqual(money, ["327.60", "100.00", "227.60"])

    def test_new_number_gets_start_job_and_no_money(self):
        html = self.sheet(41)
        self.assertIn("No job yet", html)
        self.assertIn("Start job", html)
        self.assertNotIn("Left to pay", html)
        self.assertIn("TEST ONLY: do you do brakes?", html)
        self.assertNotIn("appointments/calendar", html)

    def test_send_queues_once_to_the_right_number_and_the_sheet_says_so(self):
        response = self.send()
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/dashboard/inbox?reply=40")
        self.assertEqual(self.send().status_code, 409)  # a double tap never sends twice
        with self.Session() as db:
            replies = queued_replies(db)
        self.assertEqual([(r["phone"], r["text"]) for r in replies], [("+16235550101", "TEST ONLY: yes, ready after 4.")])
        html = self.sheet()
        self.assertIn("Jae answered", html)
        self.assertIn("Already answered", html)
        self.assertNotIn("data-sheet-form", html)

    def test_after_julie_answers_jae_cannot_send_a_second_text(self):
        self.who = 2
        self.assertEqual(self.send(text="TEST ONLY: Julie here, it's ready.").status_code, 303)
        self.who = 1
        html = self.sheet()
        self.assertIn("Julie answered", html)
        self.assertNotIn("data-sheet-form", html)
        late = self.send(text="TEST ONLY: second reply")
        self.assertEqual(late.status_code, 409)
        self.assertIn("already decided", late.json()["detail"])
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).count(), 1)
        state = self.client.get("/dispatch/40/state").json()
        self.assertEqual((state["open"], state["answeredBy"]), (False, "Julie"))

    def test_a_newer_text_blocks_send_until_it_is_read(self):
        with self.Session() as db:
            db.get(DispatchItem, 40).last_message_id = "AC40b"
            db.commit()
        self.assertEqual(self.client.get("/dispatch/40/state").json()["messageId"], "AC40b")
        late = self.send()
        self.assertEqual(late.status_code, 409)
        self.assertIn("newer customer message", late.json()["detail"])
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).count(), 0)

    def test_answered_item_links_to_the_customers_newer_text(self):
        self.send()
        with self.Session() as db:
            db.add(DispatchItem(id=42, quo_conversation_id="CN40", customer_phone="+16235550101", customer_id=5,
                                status="needs_owner", summary="TEST ONLY: ok see you at 4", last_message_id="AC42"))
            db.commit()
        self.assertIn('href="/dashboard/inbox?reply=42"', self.sheet(40))

    def test_done_no_reply_sends_nothing(self):
        self.assertEqual(self.send(decision="decline", text="").status_code, 303)
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).count(), 0)
            self.assertEqual(db.get(DispatchItem, 40).status, "declined")
        self.assertIn("closed this with no reply", self.sheet())

    def test_a_tech_login_sees_it_but_cannot_send(self):
        self.who = 3
        html = self.sheet()
        self.assertNotIn("data-sheet-form", html)
        self.assertIn("can't text customers", html)

    def test_no_sheet_without_reply_and_a_missing_item_just_shows_the_list(self):
        page = self.client.get("/dashboard/inbox")
        self.assertNotIn('<section class="rs"', page.text)
        page = self.client.get("/dashboard/inbox?reply=999")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('<section class="rs"', page.text)

    def test_opening_the_sheet_changes_nothing(self):
        self.sheet()
        self.sheet(41)
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).count(), 0)
            item = db.get(DispatchItem, 40)
            self.assertEqual((item.status, item.draft_reply, item.last_message_id), ("needs_owner", None, "AC40"))


if __name__ == "__main__":
    unittest.main()
