"""Closing a job as not going ahead takes its visits off the calendar and the bay, closes the owner's
visit reminder, and holds back booking texts that haven't gone out. Sent texts, past visits and other
jobs are left alone, and the job's money doesn't change. Made-up data, private database, no live
services; nothing is texted."""
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import agent_keys, appointment_followup, booking_confirmations, business_settings, calendar_view, money_rules
from app.appointment_model import Appointment
from app.appointments import AppointmentWindow
from app.auth import hash_password
from app.database import Base, get_db
from app.dispatch_model import DispatchAudit, DispatchItem, DispatchOutbound
from app.imperial_task_model import ImperialTask
from app.main import app
from app.models import Customer, LineItem, RepairOrder, User, Vehicle
from app.routes.appointments import find_conflict

PASSWORD = "fixture-password-1"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
SOON = NOW + timedelta(days=2)
EARLIER = NOW - timedelta(days=3)


def settings(**values):
    return patch.object(business_settings, "raw", lambda key: values.get(key))


class NotGoingAheadTests(unittest.TestCase):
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
        self.env = patch.dict(os.environ, {"IMPERIAL_TASKS_ENABLED": "true", "AGENT_API_ENABLED": "true"})
        self.env.start()
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            db.add(Customer(id=1, first_name="Pat", last_name="Sample", phone="(602) 555-0100"))
            db.add(Vehicle(id=1, customer_id=1, year=2016, make="Ford", model="Focus"))
            db.add(RepairOrder(id=5, customer_id=1, vehicle_id=1, status="waiting_approval", public_token="made-up-a"))
            db.add(RepairOrder(id=6, customer_id=1, vehicle_id=1, status="approval_received", public_token="made-up-b"))
            db.add_all([LineItem(repair_order_id=5, description="Front pads", quantity=1, unit_price=349, approval="pending"),
                        LineItem(repair_order_id=5, description="Labor", item_type="labor", quantity=2.5,
                                 unit_price=120, approval="approved"),
                        LineItem(repair_order_id=6, description="Battery", quantity=1, unit_price=180,
                                 approval="approved")])
            item = DispatchItem(quo_conversation_id="WEBBOOK5", customer_phone="+16025550100", status="closed",
                                last_message_id="booking-5",
                                category="scheduling")
            db.add(item)
            db.flush()
            self.item_id = item.id
            visits = {
                "future": self.visit(db, 5, SOON, "confirmed"),
                "tentative": self.visit(db, 5, SOON + timedelta(days=1), "tentative", bay="bay-2"),
                "past_done": self.visit(db, 5, EARLIER, "completed"),
                "other_job": self.visit(db, 6, SOON + timedelta(hours=3), "confirmed"),
            }
            for key in ("future", "other_job"):
                appointment_followup.add_reminder(db, visits[key], "user:1")
            # A confirmation still waiting for the messaging service, one handed out earlier and sent, and
            # one for the other job's visit.
            db.add_all([
                DispatchOutbound(dedupe_key=booking_confirmations.key_for(visits["future"].id),
                                 kind=booking_confirmations.KIND, item_id=item.id, status="queued"),
                DispatchOutbound(dedupe_key=booking_confirmations.key_for(visits["past_done"].id),
                                 kind=booking_confirmations.KIND, item_id=item.id, status="sent"),
                DispatchOutbound(dedupe_key=booking_confirmations.key_for(visits["other_job"].id),
                                 kind=booking_confirmations.KIND, item_id=item.id, status="queued"),
            ])
            self.visits = {k: v.id for k, v in visits.items()}
            db.commit()

    def tearDown(self):
        self.env.stop()
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    @staticmethod
    def visit(db, ro_id, start, status, bay="bay-1"):
        item = Appointment(repair_order_id=ro_id, resource_id=bay, starts_at=start, ends_at=start + timedelta(hours=1),
                           status=status, booked_value=469)
        db.add(item)
        db.flush()
        return item

    def owner(self):
        c = TestClient(app, follow_redirects=False)
        c.post("/login", data={"username": "owner", "password": PASSWORD})
        return c

    def money(self, db, ro_id):
        ro = db.get(RepairOrder, ro_id)
        lines = sorted((li.description, li.quantity, li.unit_price, li.total) for li in ro.line_items)
        visits = sorted(float(a.booked_value) for a in db.query(Appointment).filter_by(repair_order_id=ro_id))
        return lines, round(money_rules.tax_on(ro.line_items), 2), visits

    def state(self):
        with self.Session() as db:
            visits = {k: db.get(Appointment, i).status for k, i in self.visits.items()}
            tasks = {t.external_id: t.status for t in db.query(ImperialTask).filter_by(source="appointment")}
            texts = {o.dedupe_key: o.status for o in db.query(DispatchOutbound)}
            return visits, tasks, texts

    def assert_closed_cleanly(self):
        visits, tasks, texts = self.state()
        self.assertEqual(visits, {"future": "cancelled", "tentative": "cancelled", "past_done": "completed",
                                  "other_job": "confirmed"})
        self.assertEqual(tasks, {str(self.visits["future"]): "cancelled", str(self.visits["other_job"]): "open"})
        key = booking_confirmations.key_for
        self.assertEqual(texts, {key(self.visits["future"]): "skipped", key(self.visits["past_done"]): "sent",
                                 key(self.visits["other_job"]): "queued"})
        with self.Session() as db:
            # Off the calendar's coming-up list, and the bay is free again for another booking.
            sections = calendar_view.calendar_sections(db, NOW, True, True)
            upcoming = [r["id"] for d in sections["upcoming"] for r in d["rows"]]
            self.assertNotIn(self.visits["future"], upcoming)
            self.assertNotIn(self.visits["tentative"], upcoming)
            self.assertIn(self.visits["other_job"], upcoming)
            self.assertIsNone(find_conflict(db, AppointmentWindow(SOON, SOON + timedelta(hours=1), "bay-1")))
            self.assertIsNotNone(find_conflict(db, AppointmentWindow(SOON + timedelta(hours=3),
                                                                     SOON + timedelta(hours=4), "bay-1")))
            # Only the other job's confirmation is ever handed to the messaging service.
            with settings(booking_confirmation_texts="true"):
                out = booking_confirmations.due(db, NOW)
            self.assertEqual([o["key"] for o in out], [key(self.visits["other_job"])])
            self.assertEqual(db.query(DispatchAudit).filter_by(action="job_not_going_ahead").count(), 1)

    def test_owner_closing_the_job_clears_its_calendar_reminder_and_queued_text(self):
        with self.Session() as db:
            before = self.money(db, 5), self.money(db, 6)
        r = self.owner().post("/ro/5/update-status", data={"status": "cancelled"})
        self.assertEqual(r.status_code, 302, r.text)
        with self.Session() as db:
            self.assertEqual(db.get(RepairOrder, 5).status, "cancelled")
            self.assertEqual((self.money(db, 5), self.money(db, 6)), before)
        self.assert_closed_cleanly()

    def test_assistant_closing_the_job_does_the_same(self):
        with self.Session() as db:
            _, raw = agent_keys.issue(db, 1, "Claude", list(agent_keys.SCOPES), 90)
            before = self.money(db, 5)
        r = TestClient(app).post("/internal/agent/v1/jobs/5/status", headers={"Authorization": f"Bearer {raw}"},
                                 json={"status": "not going ahead"})
        self.assertEqual(r.status_code, 200, r.text)
        with self.Session() as db:
            self.assertEqual(db.get(RepairOrder, 5).status, "cancelled")
            self.assertEqual(self.money(db, 5), before)
        self.assert_closed_cleanly()

    def test_other_status_changes_leave_visits_and_texts_alone(self):
        before = self.state()
        self.owner().post("/ro/5/update-status", data={"status": "diagnosing"})
        self.assertEqual(self.state(), before)


if __name__ == "__main__":
    unittest.main()
