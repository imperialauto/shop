"""Operations queue rules and workflow on a private in-memory database.

All messages are synthetic. Uses its own engine so the shared fixture database
stays empty for test_recovery's startup assertions.
"""
import json
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import website_alerts
from app.appointment_model import Appointment
from app.database import Base, get_db
from app.dispatch import apply_policies, assess, parse_owner_command
from app.dispatch_model import DispatchAudit, DispatchEvent, DispatchItem, DispatchOutbound, DispatchPolicy, DispatchSync
from app.main import app
from app.models import Customer, LineItem, PartsOrder, RepairOrder, User, Vehicle
from app.routes import dispatch, internal_messaging

KEY = "fixture-internal-key"
HEADERS = {"X-Internal-Key": KEY}
INTAKE = "/internal/dispatch/intake"
OWNER = "+16025550199"
AZ = ZoneInfo("America/Phoenix")


def message(ident, body, conversation="CNfixture"):
    return {"conversationId": conversation, "messageId": ident, "phone": "+16025550100", "body": body}


class AssessmentTests(unittest.TestCase):
    def test_safety_cases_go_to_the_owner(self):
        for body in ("2013 Ford Fusion has a fuel leak and flashing check engine light",
                     "2013 Ford Explorer overheating with low oil pressure",
                     "my engine stopped while driving on the freeway"):
            result = assess(body)
            self.assertEqual(result.urgency, "safety", body)
            self.assertIn("high_risk", result.reasons)

    def test_routine_scheduling_needs_no_approval(self):
        result = assess("Can I book an appointment for my 2011 Mitsubishi Eclipse?")
        self.assertEqual((result.category, result.urgency, result.reasons), ("scheduling", "normal", ()))
        self.assertEqual(result.vehicle_text, "2011 Mitsubishi Eclipse")
        self.assertEqual(result.missing, ())

    def test_price_question_requires_verified_estimate(self):
        result = assess("How much for a radiator on a 2005 GMC Yukon?")
        self.assertIn("unverified_estimate", result.reasons)
        self.assertIn("Verify parts and labor", result.proposed_action)

    def test_any_price_question_needs_the_owner(self):
        result = assess("If we wanted to get it towed in 2 weeks how much would towing cost")
        self.assertEqual(result.category, "towing")
        self.assertIn("unverified_estimate", result.reasons)

    def test_missing_details_are_requested_once(self):
        result = assess("I need a tow, it won't move")
        self.assertEqual(result.category, "towing")
        self.assertEqual(result.missing, ("year, make and model", "vehicle location"))

    def test_money_and_legal_language_is_flagged(self):
        self.assertIn("refund", assess("I want my money back").reasons)
        self.assertIn("discount_credit", assess("Can you give me a discount?").reasons)
        self.assertIn("high_risk", assess("I will talk to my lawyer").reasons)

    def test_vin_is_extracted(self):
        self.assertEqual(assess("VIN 1fadp3e25gl254455 please").vin, "1FADP3E25GL254455")

    def test_locked_policies_cannot_be_relaxed(self):
        modes = {"refund": "notify", "high_risk": "notify", "discount_credit": "notify"}
        self.assertEqual(apply_policies(["refund", "high_risk", "discount_credit"], modes), ["refund", "high_risk"])


class StopCommandTests(unittest.TestCase):
    def test_stop_and_resume_words(self):
        for body in ("STOP ALL", "stop all.", "Pause everything", "pause all"):
            self.assertEqual(parse_owner_command(body), ("pause", None), body)
        for body in ("RESUME", "resume all", "start all", "restart everything"):
            self.assertEqual(parse_owner_command(body), ("resume", None), body)

    def test_ordinary_words_do_not_stop_anything(self):
        for body in ("stop", "stop by at 3", "pause", "stop all calls to Bobby", "start"):
            self.assertNotIn(parse_owner_command(body), (("pause", None), ("resume", None)), body)


class OwnerTermsTests(unittest.TestCase):
    def test_firm_words_work_with_or_without_a_number(self):
        for text in ("send it", "go ahead", "yes please", "approve", "Do it."):
            self.assertEqual(parse_owner_command(text), ("approve", None))
        self.assertEqual(parse_owner_command("send 12"), ("approve", 12))
        for text in ("skip", "don't send", "decline"):
            self.assertEqual(parse_owner_command(text), ("decline", None))

    def test_casual_words_need_a_number(self):
        for text in ("ok", "okay", "sure", "yeah", "looks good", "ok thanks", "cancel"):
            self.assertIsNone(parse_owner_command(text))
        self.assertEqual(parse_owner_command("ok 12"), ("approve", 12))
        self.assertEqual(parse_owner_command("nope #12"), ("decline", 12))

    def test_questions_stay_questions(self):
        for text in ("no calls today?", "yes what did he say", "send what", "any task?"):
            self.assertIsNone(parse_owner_command(text))


class QueueWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            with self.Session() as db:
                yield db

        self.read_only = app.state.read_only
        app.dependency_overrides[get_db] = override
        patcher = patch.object(internal_messaging, "INTERNAL_API_KEY", KEY)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash="x", role="admin"))
            db.add(Customer(id=1, first_name="TEST", last_name="ONLY", phone="602-555-0100"))
            db.commit()
        self.login = patch("app.routes.dispatch.get_current_user",
                           side_effect=lambda request, db: db.get(User, 1))

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def items(self):
        with self.Session() as db:
            return db.query(DispatchItem).order_by(DispatchItem.id).all()

    def post(self, *args):
        return self.client.post(INTAKE, json=message(*args), headers=HEADERS)

    def post_auto(self, *args):
        return self.client.post(INTAKE, json={**message(*args), "autoRepliesOn": True}, headers=HEADERS)

    def test_website_cards_and_scheduled_filter_use_the_specific_job(self):
        with self.Session() as db:
            vehicle = Vehicle(customer_id=1, year=2017, make="Ford", model="F-150")
            db.add(vehicle)
            db.flush()
            booking = RepairOrder(customer_id=1, vehicle_id=vehicle.id, status="intake")
            roadside = RepairOrder(customer_id=1, vehicle_id=vehicle.id, status="intake")
            db.add_all([booking, roadside])
            db.flush()
            starts_at = datetime.now(timezone.utc) + timedelta(days=1)
            db.add(Appointment(repair_order_id=booking.id, resource_id="bay-1", starts_at=starts_at,
                               ends_at=starts_at + timedelta(hours=1), status="confirmed"))
            booking_item = website_alerts.queue(db, booking, "booking", "Test diagnostic")
            roadside_item = website_alerts.queue(db, roadside, "request", "Test tow request", "towing")
            db.commit()

            scheduled, scheduled_jobs = dispatch._scheduled_appointments(db)
            booking_card = dispatch._card(db, booking_item, scheduled, scheduled_jobs)
            roadside_card = dispatch._card(db, roadside_item, scheduled, scheduled_jobs)
            self.assertEqual(booking_card["open_ro"].id, booking.id)
            self.assertIsNotNone(booking_card["next_appointment"])
            self.assertEqual(roadside_card["open_ro"].id, roadside.id)
            self.assertIsNone(roadside_card["next_appointment"])
            self.assertEqual([item.id for item in dispatch._select(db, "scheduled", scheduled, scheduled_jobs)],
                             [booking_item.id])

    def test_context_counts_every_job_for_the_missed_call_text(self):
        url = "/internal/messaging/context?phone=%2B16025550100"
        self.assertEqual(self.client.get(url, headers=HEADERS).json()["repairOrderCount"], 0)
        with self.Session() as db:
            vehicle = Vehicle(customer_id=1, year=2015, make="Test", model="Car")
            db.add(vehicle)
            db.flush()
            db.add(RepairOrder(customer_id=1, vehicle_id=vehicle.id, status="delivered"))
            db.commit()
        context = self.client.get(url, headers=HEADERS).json()
        self.assertEqual(context["repairOrderCount"], 1)
        self.assertIsNone(context["openRepairOrder"])
        self.assertEqual(self.client.get("/internal/messaging/context?phone=%2B16025550177", headers=HEADERS).json(),
                         {"found": False})

    def test_intake_works_in_read_only_and_requires_the_key(self):
        app.state.read_only = True
        self.assertEqual(self.client.post(INTAKE, json=message("m1", "hi")).status_code, 503)
        self.assertEqual(self.post("m1", "2013 Ford Fusion fuel leak").json()["status"], "needs_owner")
        self.assertEqual(self.items()[0].customer_id, 1)

    def test_reaction_is_not_a_customer_message(self):
        result = self.post("m1", "\u200b👍\u200b to “ Perfect, see you for your appointment Tuesday ”").json()
        self.assertTrue(result["reaction"])
        self.assertEqual(self.items(), [])
        self.assertTrue(self.post("m2", "Loved “See you then”").json()["reaction"])

    def test_arrival_reaches_the_owner_right_away(self):
        response = self.post("m1", "I'm here").json()
        item = self.items()[0]
        self.assertEqual((response["status"], item.urgency, item.category), ("needs_owner", "urgent", "arrival"))
        self.assertNotIn("year, make", item.proposed_action)
        self.assertIsNone(response["autoReply"])

    def test_voicemail_from_the_door_is_urgent(self):
        self.assertEqual(assess("Voicemail: Hi, I'm at your front door").urgency, "urgent")

    def test_upcoming_calendar_event_warns_once(self):
        now = datetime(2026, 11, 3, 9, 50, tzinfo=AZ)
        event = {"start": datetime(2026, 11, 3, 11, 0, tzinfo=AZ), "allDay": False, "title": "Sample inspection", "location": ""}
        with patch.object(dispatch.calendar_feed, "upcoming", return_value=[event]):
            first = [m for m in self.alert(now) if m["key"].startswith("calendar")]
            self.assertIn("11:00 AM: Sample inspection", first[0]["text"])
            self.mark_sent(first[0]["key"])
            self.assertEqual([m for m in self.alert(now) if m["key"].startswith("calendar")], [])

    def test_unmatched_message_is_never_silent(self):
        self.assertEqual(self.post("m1", "sounds good thank you").json()["status"], "needs_owner")

    def test_known_customer_is_never_asked_for_a_vehicle(self):
        body = message("m1", "can I book an appointment")
        body.update(autoRepliesOn=True, knownCustomer=True)
        response = self.client.post(INTAKE, json=body, headers=HEADERS).json()
        self.assertIsNone(response["autoReply"])
        self.assertEqual(response["status"], "needs_owner")

    def test_new_lead_can_still_get_the_vehicle_question(self):
        body = message("m1", "can I book an appointment")
        body.update(autoRepliesOn=True)
        response = self.client.post(INTAKE, json=body, headers=HEADERS).json()
        self.assertEqual(response["status"], "routine")
        self.assertIn("year, make and model", response["autoReply"]["text"])

    def test_reply_in_quo_closes_the_item(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        conversation = self.items()[0].quo_conversation_id
        old = self.client.post("/internal/dispatch/handled", json={"conversationId": conversation, "at": "2020-01-01T00:00:00Z"}, headers=HEADERS)
        self.assertFalse(old.json()["closed"])
        new = self.client.post("/internal/dispatch/handled", json={"conversationId": conversation, "at": "2099-01-01T00:00:00Z"}, headers=HEADERS)
        self.assertTrue(new.json()["closed"])
        self.assertEqual(self.items()[0].status, "closed")

    def test_replayed_message_changes_nothing(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.assertTrue(self.post("m1", "2013 Ford Fusion fuel leak").json()["duplicate"])
        self.assertEqual(len(self.items()), 1)
        with self.Session() as db:
            self.assertEqual(db.query(DispatchEvent).count(), 1)

    def test_follow_up_updates_one_item_and_keeps_urgency(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.post("m2", "thanks, I'm at 1200 Main St")
        items = self.items()
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0].urgency, items[0].status, items[0].last_message_id), ("safety", "needs_owner", "m2"))
        self.assertEqual(items[0].vehicle_text, "2013 Ford Fusion")

    def test_routine_policy_choice_is_honored(self):
        with self.Session() as db:
            db.add_all([DispatchPolicy(key="discount_credit", mode="notify"), DispatchPolicy(key="customer_reply", mode="notify")])
            db.commit()
        self.assertEqual(self.post("m1", "any discount for a 2011 Ford Focus?").json()["status"], "routine")

    def test_stale_decision_is_refused_after_a_newer_message(self):
        app.state.read_only = False
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.post("m2", "actually it stopped")
        item = self.items()[0]
        with self.login:
            stale = self.client.post(f"/dispatch/{item.id}/decide", follow_redirects=False,
                                     data={"decision": "approve", "expected_message_id": "m1"})
            fresh = self.client.post(f"/dispatch/{item.id}/decide", follow_redirects=False,
                                     data={"decision": "approve", "expected_message_id": "m2", "proposed_action": "Call them"})
            again = self.client.post(f"/dispatch/{item.id}/decide", follow_redirects=False,
                                     data={"decision": "approve", "expected_message_id": "m2"})
        self.assertEqual((stale.status_code, fresh.status_code, again.status_code), (409, 303, 409))
        item = self.items()[0]
        self.assertEqual((item.status, item.proposed_action, item.decided_by), ("approved", "Call them", 1))

    def test_new_message_after_a_decision_opens_a_new_item(self):
        app.state.read_only = False
        self.post("m1", "2013 Ford Fusion fuel leak")
        item = self.items()[0]
        with self.login:
            self.client.post(f"/dispatch/{item.id}/decide", data={"decision": "decline", "expected_message_id": "m1"})
        self.post("m2", "please call me")
        self.assertEqual([i.status for i in self.items()], ["declined", "needs_owner"])

    def test_nothing_is_sent(self):
        with patch("app.routes.webhooks.send_sms") as send:
            self.post("m1", "2013 Ford Fusion fuel leak")
        send.assert_not_called()

    def test_owner_decisions_need_a_login(self):
        app.state.read_only = False
        self.post("m1", "hello")
        item = self.items()[0]
        response = self.client.post(f"/dispatch/{item.id}/decide", data={"decision": "approve", "expected_message_id": "m1"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.items()[0].status, "needs_owner")

    def test_policy_form_keeps_locked_rules(self):
        app.state.read_only = False
        with patch("app.routes.dispatch.get_current_user", side_effect=lambda request, db: db.get(User, 1)):
            response = self.client.post("/dispatch/policies", follow_redirects=False,
                                        data={"refund": "notify", "discount_credit": "notify"})
        self.assertEqual(response.status_code, 303)
        with self.Session() as db:
            self.assertEqual(db.get(DispatchPolicy, "refund").mode, "approve")
            self.assertEqual(db.get(DispatchPolicy, "discount_credit").mode, "notify")

    def test_actions_are_audited_without_message_text(self):
        app.state.read_only = False
        self.post("m1", "private fuel leak detail on a 2013 Ford Fusion")
        item = self.items()[0]
        with self.login:
            self.client.post(f"/dispatch/{item.id}/decide", data={"decision": "approve", "expected_message_id": "m1"})
            closed = self.client.post(f"/dispatch/{item.id}/close", follow_redirects=False)
        self.assertEqual(closed.status_code, 303)
        with self.Session() as db:
            rows = db.query(DispatchAudit).order_by(DispatchAudit.id).all()
        self.assertEqual([(r.actor, r.action) for r in rows],
                         [("system", "message_received"), ("owner", "owner_approve"), ("owner", "owner_close")])
        self.assertFalse(any("private" in (r.detail or "") for r in rows))

    def test_sync_failures_escalate_and_recover(self):
        app.state.read_only = True
        for _ in range(3):
            self.client.post("/internal/dispatch/sync", headers=HEADERS, json={"source": "quo_recovery", "ok": False})
        with self.Session() as db:
            self.assertTrue(dispatch._sync_health(db)[0]["problem"])
        self.client.post("/internal/dispatch/sync", headers=HEADERS, json={"source": "quo_recovery", "ok": True})
        with self.Session() as db:
            self.assertFalse(dispatch._sync_health(db)[0]["problem"])
            self.assertEqual(db.get(DispatchSync, "quo_recovery").consecutive_failures, 0)

    def test_filters_separate_the_queue(self):
        app.state.read_only = False
        self.post("m1", "2013 Ford Fusion fuel leak", "CNone")
        self.post("m2", "hello there", "CNtwo")
        self.post("m3", "2011 Ford Focus question", "CNthree")
        third = self.items()[2]
        with self.login:
            self.client.post(f"/dispatch/{third.id}/decide", data={"decision": "approve", "expected_message_id": "m3"})
        with self.Session() as db:
            counts = {view: len(dispatch.dashboard_context(db, view)["dispatch_items"]) for view in dispatch.VIEWS}
            self.assertEqual(dispatch.dashboard_context(db, "nonsense")["dispatch_view"], "open")
        self.assertEqual(counts, {"open": 2, "urgent": 1, "approval": 2, "customer": 1, "scheduled": 0, "completed": 0})

    def test_dashboard_renders_cards(self):
        app.state.read_only = True
        self.post("m1", "2013 Ford Fusion fuel leak")
        with patch("app.main.get_current_user", side_effect=lambda request, db: db.get(User, 1)):
            page = self.client.get("/dashboard")
            inbox = self.client.get("/dashboard/inbox")
            old_link = self.client.get("/dashboard?view=approval", follow_redirects=False)
        self.assertEqual(page.status_code, 200)
        self.assertIn("TEST ONLY", page.text)  # Home shows the top of the queue, with its actions
        self.assertIn("Nothing priced yet", page.text)
        self.assertEqual(inbox.status_code, 200)  # the whole queue, filters and rules on its own page
        self.assertIn("TEST ONLY", inbox.text)
        self.assertIn("Awaiting approval", inbox.text)
        self.assertIn('href="/dashboard/inbox?view=approval"', inbox.text)
        self.assertEqual(old_link.headers["location"], "/dashboard/inbox?view=approval")

    def test_hours_question_gets_one_reply_a_week(self):
        first = self.post_auto("m1", "what are your hours?").json()
        self.assertIn("Suite 508", first["autoReply"]["text"])
        self.assertIn("Mon-Fri 11 AM-7 PM and Sat 12-5 PM", first["autoReply"]["text"])
        self.assertIsNone(self.post_auto("m2", "what are your hours?").json()["autoReply"])

    def test_vehicle_question_is_only_asked_once_and_only_when_missing(self):
        reply = self.post_auto("m1", "I have a noise when I brake").json()["autoReply"]
        self.assertIn("year, make and model", reply["text"])
        self.assertIsNone(self.post_auto("m2", "It's getting worse, there's a noise").json()["autoReply"])
        known = self.post_auto("m3", "2011 Ford Focus has a noise", "CNother").json()
        self.assertIsNone(known["autoReply"])

    def test_sensitive_messages_never_get_an_auto_reply(self):
        for ident, body in enumerate(("Where are you? I have a fuel leak", "what are your hours and how much for brakes?",
                                      "I need a refund, are you open?")):
            result = self.post(f"s{ident}", body, f"CN{ident}").json()
            self.assertIsNone(result["autoReply"], body)

    def test_auto_reply_policy_can_be_turned_off(self):
        with self.Session() as db:
            db.add(DispatchPolicy(key="auto_hours_address", mode="off"))
            db.commit()
        self.assertIsNone(self.post("m1", "what are your hours?").json()["autoReply"])

    def test_recovered_messages_do_not_auto_reply(self):
        response = self.client.post(INTAKE, headers=HEADERS, json={**message("m1", "what are your hours?"), "recovery": True})
        self.assertIsNone(response.json()["autoReply"])

    def owner_text(self, ident, body):
        return self.client.post(INTAKE, headers=HEADERS, json={"conversationId": "CNowner", "messageId": ident, "phone": OWNER, "body": body}).json()

    def alert(self, now=None):
        with self.Session() as db, patch.object(dispatch, "OWNER_PHONE", OWNER):
            return dispatch.due_owner_messages(db, now or datetime(2026, 11, 2, 9, 0, tzinfo=AZ))

    def mark_sent(self, key):
        self.assertEqual(self.client.post("/internal/dispatch/outbound", headers=HEADERS, json={"key": key, "status": "sent"}).status_code, 200)

    def stop(self, ident="stop1"):
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            return self.owner_text(ident, "STOP ALL")

    def start_again(self, ident="go1"):
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            return self.owner_text(ident, "RESUME")

    def tick(self):
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            return self.client.post("/internal/dispatch/tick", headers=HEADERS).json()

    def report_backup(self, ok):
        response = self.client.post("/internal/dispatch/sync", headers=HEADERS, json={"source": "backup", "ok": ok, "detail": "x"})
        self.assertEqual(response.status_code, 200)

    def test_alert_rules_turn_off_optional_texts_only(self):
        from app import alert_rules
        ten = datetime(2026, 11, 2, 10, 30, tzinfo=AZ)
        self.post("m1", "2013 Ford Fusion fuel leak")
        with patch.object(alert_rules, "rules", return_value={"quiet_start": "", "quiet_end": "", "off": ["owner_daily"]}):
            keys = [m["key"] for m in self.alert(ten)]
        self.assertFalse(any(k.startswith("daily:") for k in keys))
        self.assertTrue(any(k.startswith("alert:") for k in keys))  # customer messages can't be turned off
        self.assertTrue(any(m["key"].startswith("daily:") for m in self.alert(ten)))  # back on, it sends

    def test_alert_rule_clock(self):
        from app import alert_rules
        overnight = {"quiet_start": "21:00", "quiet_end": "07:00", "off": []}
        self.assertTrue(alert_rules.in_quiet_hours(datetime(2026, 11, 2, 23, 0, tzinfo=AZ), overnight))
        self.assertTrue(alert_rules.in_quiet_hours(datetime(2026, 11, 2, 6, 59, tzinfo=AZ), overnight))
        self.assertFalse(alert_rules.in_quiet_hours(datetime(2026, 11, 2, 7, 0, tzinfo=AZ), overnight))
        self.assertTrue(alert_rules.allowed("owner_backup", False, False, datetime(2026, 11, 2, 23, 0, tzinfo=AZ), overnight))

    def test_quiet_hours_hold_normal_texts_but_not_urgent_ones(self):
        from app import alert_rules
        ten = datetime(2026, 11, 2, 10, 30, tzinfo=AZ)
        quiet = {"quiet_start": "10:00", "quiet_end": "11:00", "off": []}
        self.post("m1", "2013 Ford Fusion fuel leak")
        with patch.object(alert_rules, "rules", return_value=quiet):
            keys = [m["key"] for m in self.alert(ten)]
        self.assertTrue(any(k.startswith("alert:") for k in keys))  # safety still comes through
        self.assertFalse(any(k.startswith("daily:") for k in keys))
        self.assertTrue(any(m["key"].startswith("daily:") for m in self.alert(ten.replace(hour=11, minute=5))))  # held, then sent

    def test_failed_backup_texts_the_owner_once_a_day(self):
        now = datetime.now(AZ).replace(hour=9)
        self.report_backup(True)
        self.assertEqual(self.alert(now), [])
        self.report_backup(False)
        due = self.alert(now)
        self.assertEqual(len(due), 1)
        self.assertIn("backup", due[0]["text"])
        self.mark_sent(due[0]["key"])
        self.assertEqual(self.alert(now), [])

    def test_silent_backup_counts_as_failed(self):
        self.report_backup(True)
        later = datetime.now(AZ).replace(hour=9) + timedelta(days=2)
        self.assertTrue(any("backup" in row["text"] for row in self.alert(later)))

    def test_older_text_intake_stays_off_by_default(self):
        app.state.read_only = False
        with patch("app.routes.webhooks.OPENPHONE_SIGNING_SECRET", "x"), patch("app.routes.webhooks.verify_signature", return_value=True), \
                patch("app.routes.webhooks.send_sms") as send:
            response = self.client.post("/webhooks/openphone", headers={"x-openphone-signature": "s"},
                                        content=json.dumps({"type": "message.received", "data": {"object": {"from": "+16025550100", "body": "hi"}}}))
        self.assertEqual(response.json()["status"], "ignored")
        send.assert_not_called()

    def test_stop_all_holds_alerts_until_resume(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.assertIn("RESUME", self.stop()["ownerReply"])
        self.assertEqual(self.tick()["messages"], [])
        self.assertEqual(self.tick()["paused"], True)
        self.assertIn("Back on", self.start_again()["ownerReply"])
        self.assertEqual(len(self.alert()), 1)

    def test_configured_owner_limit_spreads_held_alerts_across_checks(self):
        self.stop()
        self.post("limit1", "2013 Ford Fusion fuel leak", "CNlimit1")
        self.post("limit2", "2013 Ford Fusion fuel leak", "CNlimit2")
        self.assertEqual(self.tick()["messages"], [])
        self.start_again()
        with patch.object(dispatch.business_settings, "owner_alert_batch_limit", return_value=0):
            self.assertEqual(self.alert(), [])
        with patch.object(dispatch.business_settings, "owner_alert_batch_limit", return_value=1):
            first = self.alert()
            second = self.alert()
        self.assertEqual((len(first), len(second)), (1, 1))
        self.assertNotEqual(first[0]["key"], second[0]["key"])

    def test_stop_all_blocks_yes_and_edit_and_auto_replies(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        item = self.items()[0]
        self.mark_sent(self.alert()[0]["key"])
        self.stop()
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            for ident, body in (("y1", f"yes {item.id}"), ("e1", f"edit {item.id} hello")):
                reply = self.owner_text(ident, body)
                self.assertNotIn("customerReply", reply)
                self.assertIn("RESUME", reply["ownerReply"])
        self.assertEqual(self.items()[0].status, item.status)
        self.assertIsNone(self.post_auto("m2", "what are your hours?", "CNother").json()["autoReply"])

    def test_stop_all_cancels_dashboard_replies_for_good(self):
        with self.Session() as db:
            db.add(DispatchItem(id=50, quo_conversation_id="CNq", customer_phone="+16025550100", summary="x", category="repair",
                                urgency="normal", status="approved", draft_reply="hi", last_message_id="m9"))
            db.add(DispatchOutbound(dedupe_key="dashboard:50:m9", kind=dispatch.DASHBOARD_REPLY, item_id=50, status="queued"))
            db.commit()
        self.assertIn("1 waiting", self.stop()["ownerReply"])
        self.start_again()
        self.assertEqual(self.tick()["customerReplies"], [])
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).filter_by(dedupe_key="dashboard:50:m9").one().status, "skipped")

    def test_texts_queued_while_stopped_are_held_at_resume(self):
        """A pickup or review text queued during STOP ALL never goes out on RESUME by itself."""
        self.stop()
        with self.Session() as db:
            db.add(DispatchItem(id=51, quo_conversation_id="PICKUP7", customer_phone="+16025550100", summary="x",
                                category="pickup_text", urgency="normal", status="approved", draft_reply="Ready", last_message_id="m9"))
            db.add(DispatchOutbound(dedupe_key="pickup:7:51:m9", kind=dispatch.DASHBOARD_REPLY, item_id=51, status="queued"))
            db.commit()
        self.assertIn("1 customer texts queued while stopped were held", self.start_again()["ownerReply"])
        self.assertEqual(self.tick()["customerReplies"], [])
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).filter_by(dedupe_key="pickup:7:51:m9").one().status, "skipped")
            self.assertEqual(db.get(DispatchItem, 51).status, "needs_owner")  # back on the list for a fresh Send
            self.assertTrue(db.query(DispatchAudit).filter_by(item_id=51, action="held_by_stop_all").first())
        self.assertNotIn("held", self.start_again("go2")["ownerReply"])  # a RESUME while running holds nothing

    def test_stop_all_cancels_every_kind_of_queued_text(self):
        with self.Session() as db:
            db.add(DispatchItem(id=52, quo_conversation_id="BOOK1", customer_phone="+16025550100", summary="x",
                                category="general", urgency="normal", status="routine", last_message_id="m1"))
            db.add(DispatchOutbound(dedupe_key="bookconf:1", kind="booking_confirm", item_id=52, status="queued"))
            db.commit()
        self.stop()
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).filter_by(dedupe_key="bookconf:1").one().status, "skipped")
            self.assertEqual(db.get(DispatchItem, 52).status, "routine")  # an open item stays as it was

    def test_the_texting_service_can_read_the_stop_switch(self):
        self.assertEqual(self.client.get("/internal/dispatch/sending").status_code, 401)
        self.assertEqual(self.client.get("/internal/dispatch/sending", headers=HEADERS).json(), {"paused": False})
        self.stop()
        self.assertEqual(self.client.get("/internal/dispatch/sending", headers=HEADERS).json(), {"paused": True})

    def test_tick_hands_over_no_followups_or_confirmations_when_their_switch_is_off(self):
        from app import booking_confirmations, customer_followups
        app.state.read_only = False
        with patch.object(dispatch, "OWNER_PHONE", OWNER), \
                patch.object(customer_followups, "enabled", return_value=True), \
                patch.object(customer_followups, "due", return_value=[{"key": "f"}]) as followups, \
                patch.object(booking_confirmations, "due", return_value=[{"key": "b"}]) as booked:
            off = self.client.post("/internal/dispatch/tick?followups=false&confirmations=false", headers=HEADERS).json()
            followups.assert_not_called()
            booked.assert_not_called()
            on = self.client.post("/internal/dispatch/tick", headers=HEADERS).json()
        self.assertEqual((off["customerFollowups"], off["bookingConfirmations"]), ([], []))
        self.assertEqual((on["customerFollowups"], on["bookingConfirmations"]), ([{"key": "f"}], [{"key": "b"}]))

    def test_owner_is_matched_on_the_whole_number(self):
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            for phone in (OWNER, "6025550199", "(602) 555-0199", "16025550199"):
                self.assertTrue(dispatch._is_owner(phone), phone)
            for phone in ("+446025550199", "+526025550199", "+16025550198", ""):
                self.assertFalse(dispatch._is_owner(phone), phone)
        with patch.object(dispatch, "OWNER_PHONE", ""):
            self.assertFalse(dispatch._is_owner(""))
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            foreign = self.client.post(INTAKE, headers=HEADERS, json={"conversationId": "CNf", "messageId": "f1",
                                                                       "phone": "+446025550199", "body": "STOP ALL"}).json()
            self.assertNotIn("owner", foreign)
        with self.Session() as db:
            self.assertFalse(dispatch.is_paused(db))  # a look-alike number can't stop the shop's texts

    def test_a_repeat_delivery_of_the_owners_text_is_still_his(self):
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.owner_text("o1", "what's open?")
            again = self.owner_text("o1", "what's open?")
        self.assertEqual((again["duplicate"], again["owner"]), (True, True))

    def test_owner_texts_never_count_as_a_customer_yes(self):
        from app import config, text_approval
        with self.Session() as db:
            db.add(Customer(id=77, first_name="Jae", last_name="Shop", phone="602-555-0199"))
            db.commit()
        seen = []
        with patch.object(config, "OWNER_PHONE", OWNER), \
                patch.object(text_approval, "handle_inbound", side_effect=lambda db, customer, comm: seen.append(customer.id)):
            for phone, ident in ((OWNER, "q1"), ("+16025550100", "q2")):
                response = self.client.post("/internal/messaging/communications", headers=HEADERS,
                                            json={"phone": phone, "direction": "inbound", "body": "YES", "externalId": ident})
                self.assertTrue(response.json()["logged"])
        self.assertEqual(seen, [1])  # only the customer's YES is read as an approval

    def test_dashboard_switch_works_while_read_only(self):
        app.state.read_only = True
        with self.login:
            response = self.client.post("/dispatch/sending", data={"action": "stop"}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        with self.Session() as db:
            self.assertTrue(dispatch.is_paused(db))

    def test_approval_text_is_sent_once_and_yes_approves(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        item = self.items()[0]
        due = self.alert()
        self.assertEqual(len(due), 1)
        self.assertIn(f"DONE {item.id}", due[0]["text"])
        self.assertTrue(due[0]["text"].startswith("URGENT"))
        self.mark_sent(due[0]["key"])
        self.assertEqual(self.alert(), [])
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            reply = self.owner_text("o1", f"yes {item.id}")
        self.assertTrue(reply["owner"])
        self.assertIn(f"Approved #{item.id}", reply["ownerReply"])
        self.assertEqual(self.items()[0].status, "approved")
        self.assertEqual(len(self.items()), 1)

    def draft(self, item_id, ident, conversation="CNfixture", body="We can take a look today."):
        return self.client.post("/internal/dispatch/draft", headers=HEADERS, json={"conversationId": conversation, "messageId": ident, "body": body}).json()

    def test_alert_shows_the_draft_and_yes_sends_it_once(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        item = self.items()[0]
        self.assertTrue(self.draft(item.id, "m1")["recorded"])
        due = self.alert()[0]
        self.assertIn("TEST ONLY - 2013 Ford Fusion", due["text"])
        self.assertIn("Send: We can take a look today.", due["text"])
        self.assertIn(f"YES {item.id} sends it", due["text"])
        self.mark_sent(due["key"])
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            reply = self.owner_text("o1", f"YES {item.id}")
            again = self.owner_text("o2", f"YES {item.id}")
        self.assertEqual(reply["customerReply"]["text"], "We can take a look today.")
        self.assertEqual(reply["customerReply"]["messageId"], "m1")
        self.assertNotIn("customerReply", again)

    def test_edit_sends_the_owner_version(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        item = self.items()[0]
        self.draft(item.id, "m1")
        self.mark_sent(self.alert()[0]["key"])
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            reply = self.owner_text("o1", f"edit {item.id} Don't drive it, I'll call you in 10.")
        self.assertEqual(reply["customerReply"]["text"], "Don't drive it, I'll call you in 10.")
        self.assertEqual(self.items()[0].status, "approved")

    def test_no_sends_nothing_and_stale_drafts_are_dropped(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        item = self.items()[0]
        self.draft(item.id, "m1")
        self.mark_sent(self.alert()[0]["key"])
        self.post("m2", "it got worse")
        self.assertIsNone(self.items()[0].draft_reply)
        self.assertFalse(self.draft(item.id, "m1")["recorded"])
        self.draft(item.id, "m2")
        self.mark_sent(self.alert()[0]["key"])
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            reply = self.owner_text("o1", f"NO {item.id}")
        self.assertNotIn("customerReply", reply)
        self.assertIn("Nothing was sent", reply["ownerReply"])

    def test_non_urgent_alert_waits_briefly_for_its_draft(self):
        self.post("m1", "How much for brakes on a 2011 Ford Focus?")
        alerts = lambda: [m for m in self.alert(datetime.now(AZ)) if m["key"].startswith("alert")]
        self.assertEqual(alerts(), [])
        self.draft(1, "m1")
        self.assertEqual(alerts(), [])

    def test_contact_label_shows_in_alerts_and_is_not_repeated(self):
        data = {**message("m1", "2011 Mitsubishi Eclipse has a fuel leak", "CNlabel"), "phone": "+16025550111", "contactName": "2011 Mitsubishi Eclipse Inspection"}
        self.client.post(INTAKE, headers=HEADERS, json=data)
        text = self.alert()[0]["text"]
        self.assertTrue(text.startswith("URGENT #1 2011 Mitsubishi Eclipse Inspection\n"))

    def test_intake_reports_details_for_contact_saving(self):
        result = self.post("m1", "2013 Ford Fusion fuel leak").json()
        self.assertEqual((result["vehicleText"], result["category"]), ("2013 Ford Fusion", "repair"))

    def test_sona_answered_call_is_not_misclassified_as_missed(self):
        data = {**message("answered1", "2015 Nissan Sentra wont start", "CNsona"), "kind": "call", "callOutcome": "answered"}
        result = self.client.post(INTAKE, headers=HEADERS, json=data).json()
        self.assertEqual(result["status"], "needs_owner")  # still escalates for follow-up
        item = self.items()[0]
        self.assertNotIn("missed_call", json.loads(item.approval_reasons))
        self.assertIn("customer_reply", json.loads(item.approval_reasons))

    def test_unknown_legacy_call_still_goes_to_owner_without_missed_label(self):
        data = {**message("unknown1", "2015 Nissan Sentra wont start", "CNlegacy"), "kind": "call"}
        result = self.client.post(INTAKE, headers=HEADERS, json=data).json()
        self.assertEqual(result["status"], "needs_owner")
        self.assertNotIn("missed_call", json.loads(self.items()[0].approval_reasons))

    def test_missed_call_needs_the_owner_and_yes_checks_the_text_thread(self):
        data = {**message("call1", "Voicemail: please call me"), "kind": "call", "callOutcome": "voicemail", "threadMessageId": "text9", "recovery": True}
        result = self.client.post(INTAKE, headers=HEADERS, json=data).json()
        self.assertEqual(result["status"], "needs_owner")
        self.assertIsNone(result["autoReply"])
        item = self.items()[0]
        self.draft(item.id, "call1")
        self.mark_sent(self.alert()[0]["key"])
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            reply = self.owner_text("o1", f"YES {item.id}")
        self.assertEqual(reply["customerReply"]["messageId"], "text9")

    def test_replayed_message_labels_an_older_item(self):
        data = {**message("m1", "hello", "CNold"), "phone": "+16025550111"}
        self.client.post(INTAKE, headers=HEADERS, json=data)
        self.client.post(INTAKE, headers=HEADERS, json={**data, "contactName": "Melo Pontiac G6"})
        self.assertEqual(self.items()[0].contact_name, "Melo Pontiac G6")

    def test_yes_is_refused_after_a_newer_customer_message(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        item = self.items()[0]
        self.mark_sent(self.alert()[0]["key"])
        self.post("m2", "it's on fire now")
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            reply = self.owner_text("o1", f"YES {item.id}")
        self.assertIn("newer customer message", reply["ownerReply"])
        self.assertEqual(self.items()[0].status, "needs_owner")
        self.assertEqual(len(self.alert()), 1)  # the newer message alerts again

    def test_only_the_owner_number_can_decide(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        item = self.items()[0]
        self.mark_sent(self.alert()[0]["key"])
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.post("m2", f"YES {item.id}", "CNstranger")
        self.assertEqual(self.items()[0].status, "needs_owner")

    def test_failed_owner_text_is_offered_again(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        key = self.alert()[0]["key"]
        self.client.post("/internal/dispatch/outbound", headers=HEADERS, json={"key": key, "status": "failed"})
        self.assertEqual(self.alert()[0]["key"], key)

    def test_daily_summary_runs_once_at_ten_and_not_on_sunday(self):
        monday = datetime(2026, 11, 2, 10, 5, tzinfo=AZ)
        due = self.alert(monday)
        self.assertEqual([m["key"] for m in due], ["daily:2026-11-02"])
        self.assertIn("App bookings today: 0", due[0]["text"])
        self.assertEqual(self.alert(monday), [])
        self.assertEqual(self.alert(datetime(2026, 11, 1, 10, 5, tzinfo=AZ)), [])

    def set_updated(self, when, status=None):
        with self.Session() as db:
            row = db.query(DispatchItem).one()
            row.updated_at = when.astimezone(timezone.utc)
            row.status = status or row.status
            db.commit()

    def urgent_due(self, now):
        return [m for m in self.alert(now) if m["key"].startswith(("urgent", "nudges", "later"))]

    def send_due(self, now):
        due = self.urgent_due(now)
        for m in due:
            self.mark_sent(m["key"])
        return due

    def test_urgent_item_reminds_twice_with_growing_gaps_then_stops(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.mark_sent(self.alert()[0]["key"])
        self.set_updated(datetime(2026, 11, 3, 12, 0, tzinfo=AZ))
        at = lambda h, m: datetime(2026, 11, 3, h, m, tzinfo=AZ)
        self.assertEqual(self.send_due(at(12, 20)), [])
        first = self.send_due(at(12, 31))
        self.assertEqual(len(first), 1)
        self.assertIn("waiting 31m", first[0]["text"])
        self.assertNotIn("last reminder", first[0]["text"])
        for minute in (40, 59):  # no half-hourly repeat
            self.assertEqual(self.send_due(at(13, minute)), [])
        second = self.send_due(at(14, 0))
        self.assertEqual(len(second), 1)
        self.assertIn("(last reminder today)", second[0]["text"])
        # Nothing more that day, through the urgent window and the afternoon digests.
        for hour in (14, 15, 16, 17, 18):
            for minute in (0, 30):
                self.assertEqual(self.send_due(at(hour, minute)), [], f"{hour}:{minute}")

    def test_the_nov_17_pattern_sends_two_reminders_not_seven(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.mark_sent(self.alert()[0]["key"])
        self.set_updated(datetime(2026, 11, 17, 14, 39, tzinfo=AZ))
        sent = []
        when = datetime(2026, 11, 17, 14, 45, tzinfo=AZ)
        while when < datetime(2026, 11, 17, 19, 0, tzinfo=AZ):  # every 5 minutes, like the tick
            sent += self.send_due(when)
            when += timedelta(minutes=5)
        self.assertEqual(len(sent), 2)

    def test_overdue_steps_collapse_into_one_text(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.mark_sent(self.alert()[0]["key"])
        self.set_updated(datetime(2026, 11, 3, 10, 0, tzinfo=AZ))  # before follow-up hours
        due = self.send_due(datetime(2026, 11, 3, 12, 5, tzinfo=AZ))
        self.assertEqual(len(due), 1)
        self.assertIn("last reminder", due[0]["text"])
        self.assertEqual(self.send_due(datetime(2026, 11, 3, 12, 35, tzinfo=AZ)), [])

    def test_urgent_item_gets_one_reminder_the_next_day(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.mark_sent(self.alert()[0]["key"])
        self.set_updated(datetime(2026, 11, 3, 12, 0, tzinfo=AZ))
        self.send_due(datetime(2026, 11, 3, 12, 31, tzinfo=AZ))
        self.send_due(datetime(2026, 11, 3, 14, 1, tzinfo=AZ))
        self.assertEqual(self.send_due(datetime(2026, 11, 4, 11, 0, tzinfo=AZ)), [])  # waits for a digest hour
        next_day = self.send_due(datetime(2026, 11, 4, 13, 0, tzinfo=AZ))
        self.assertEqual(len(next_day), 1)
        self.assertTrue(next_day[0]["key"].startswith("nudges:"))
        self.assertEqual(self.send_due(datetime(2026, 11, 4, 15, 0, tzinfo=AZ)), [])

    def test_a_new_customer_message_starts_the_reminders_over(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.mark_sent(self.alert()[0]["key"])
        self.set_updated(datetime(2026, 11, 3, 12, 0, tzinfo=AZ))
        self.send_due(datetime(2026, 11, 3, 12, 31, tzinfo=AZ))
        self.send_due(datetime(2026, 11, 3, 14, 1, tzinfo=AZ))
        with self.Session() as db:
            row = db.query(DispatchItem).one()
            row.last_message_id = "m2"
            row.updated_at = datetime(2026, 11, 3, 15, 0, tzinfo=AZ).astimezone(timezone.utc)
            db.commit()
        self.assertEqual(len(self.send_due(datetime(2026, 11, 3, 15, 31, tzinfo=AZ))), 1)

    def test_failed_reminder_is_offered_again(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.mark_sent(self.alert()[0]["key"])
        self.set_updated(datetime(2026, 11, 3, 12, 0, tzinfo=AZ))
        key = self.urgent_due(datetime(2026, 11, 3, 12, 31, tzinfo=AZ))[0]["key"]
        self.client.post("/internal/dispatch/outbound", headers=HEADERS, json={"key": key, "status": "failed"})
        self.assertEqual([m["key"] for m in self.urgent_due(datetime(2026, 11, 3, 12, 36, tzinfo=AZ))], [key])

    def test_normal_items_come_as_one_digest(self):
        self.post("m1", "How much for brakes on a 2011 Ford Focus?", "CN1")
        self.post("m2", "How much for a 2012 Ford Escape tune up?", "CN2")
        with self.Session() as db:
            for row in db.query(DispatchItem).all():
                row.updated_at = datetime(2026, 11, 3, 9, 0, tzinfo=AZ)
            db.commit()
        digest = [m for m in self.alert(datetime(2026, 11, 3, 13, 5, tzinfo=AZ)) if m["key"].startswith("nudges")]
        self.assertEqual(len(digest), 2)
        self.assertTrue(all("waiting" in m["text"] for m in digest))
        self.assertEqual([m for m in self.alert(datetime(2026, 11, 3, 14, 5, tzinfo=AZ)) if m["key"].startswith(("nudges", "urgent"))], [])

    def test_nothing_goes_out_when_the_shop_is_closed(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.mark_sent(self.alert()[0]["key"])
        self.set_updated(datetime(2026, 11, 3, 12, 0, tzinfo=AZ))
        self.assertEqual([m for m in self.alert(datetime(2026, 11, 3, 21, 0, tzinfo=AZ)) if m["key"].startswith(("urgent", "nudges"))], [])

    def test_older_items_leave_reminders_but_stay_findable(self):
        self.post("m1", "How much for brakes on a 2011 Ford Focus?")
        self.set_updated(datetime(2026, 10, 25, 12, 0, tzinfo=AZ))
        keys = [m["key"] for m in self.alert(datetime(2026, 11, 3, 13, 0, tzinfo=AZ))]
        self.assertFalse([k for k in keys if k.startswith("nudges")])
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.assertIn("#1", self.owner_text("o1", "OLD")["ownerReply"])

    def test_done_closes_several_items_without_sending(self):
        self.post("m1", "How much for brakes on a 2011 Ford Focus?", "CN1")
        self.post("m2", "How much for a 2012 Ford Escape tune up?", "CN2")
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            reply = self.owner_text("o1", "DONE 1, 2 99")
        self.assertIn("Closed #1, #2", reply["ownerReply"])
        self.assertIn("#99 not open", reply["ownerReply"])
        self.assertNotIn("customerReply", reply)
        self.assertEqual([i.status for i in self.items()], ["closed", "closed"])

    def test_later_snoozes_until_the_time_passes(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.mark_sent(self.alert()[0]["key"])
        now = datetime.now(AZ).replace(hour=12, minute=0, second=0, microsecond=0)
        if now.weekday() == 6:
            now += timedelta(days=1)
        self.set_updated(now - timedelta(hours=1))
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.assertIn("remind you", self.owner_text("o1", "LATER 1")["ownerReply"])
        with self.Session() as db:
            row = db.query(DispatchAudit).filter(DispatchAudit.action == "follow_up_due").one()
            row.detail = (now + timedelta(hours=2)).isoformat()
            row.created_at = now.astimezone(timezone.utc)
            db.commit()
        due = lambda when: [m for m in self.alert(when) if m["key"].startswith(("urgent", "nudges", "later"))]
        self.assertEqual(due(now + timedelta(minutes=30)), [])
        back = due(now + timedelta(hours=3))
        self.assertEqual(len(back), 1)
        self.assertTrue(back[0]["key"].startswith("later:"))
        self.mark_sent(back[0]["key"])
        self.assertEqual(due(now + timedelta(hours=3, minutes=30)), [])  # LATER brings it back once
        self.assertEqual(due(now + timedelta(hours=5)), [])

    def test_a_promise_comes_back_as_a_reminder(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.draft(1, "m1", body="I'll check on the cost and get back to you shortly.")
        self.mark_sent(self.alert()[0]["key"])
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.assertIn("customerReply", self.owner_text("o1", "YES 1"))
        with self.Session() as db:
            due = db.query(DispatchAudit).filter(DispatchAudit.action == "follow_up_due").one()
            self.assertIsNotNone(due.detail)
            due.detail = datetime(2026, 11, 3, 12, 0, tzinfo=AZ).isoformat()
            due.created_at = datetime(2026, 11, 3, 10, 0, tzinfo=AZ).astimezone(timezone.utc)
            db.commit()
        self.set_updated(datetime(2026, 11, 3, 10, 0, tzinfo=AZ))
        due = [m for m in self.alert(datetime(2026, 11, 3, 12, 5, tzinfo=AZ)) if m["key"].startswith("nudges")]
        self.assertIn("You promised a reply", due[0]["text"])

    def test_a_plain_answer_needs_no_follow_up(self):
        self.post("m1", "How much for brakes on a 2011 Ford Focus?")
        self.draft(1, "m1", body="A basic diagnostic screening is $75.")
        self.mark_sent(self.alert(datetime.now(AZ) + timedelta(seconds=40))[0]["key"])
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.owner_text("o1", "YES 1")
        with self.Session() as db:
            self.assertEqual(db.query(DispatchAudit).filter(DispatchAudit.action == "follow_up_due").count(), 0)

    def test_no_reply_becomes_an_fyi_and_stops_reminders(self):
        self.post("m1", "I put it in the trunk of the vehicle")
        self.assertTrue(self.draft(1, "m1", body="NO_REPLY_NEEDED")["recorded"])
        item = self.items()[0]
        self.assertEqual((item.status, item.draft_reply), ("routine", ""))
        message_ = self.alert(datetime.now(AZ) + timedelta(seconds=40))[0]
        self.assertIn("FYI", message_["text"])
        self.assertIn("Nothing needed", message_["text"])

    def test_sensitive_message_cannot_become_no_reply(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.assertFalse(self.draft(1, "m1", body="NO_REPLY_NEEDED")["recorded"])
        self.assertEqual(self.items()[0].status, "needs_owner")

    def test_urgent_repeats_stop_after_four_hours(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        self.mark_sent(self.alert()[0]["key"])
        self.set_updated(datetime(2026, 11, 3, 11, 0, tzinfo=AZ))
        self.assertEqual([m for m in self.alert(datetime(2026, 11, 3, 16, 10, tzinfo=AZ)) if m["key"].startswith("urgent")], [])

    def test_dashboard_reply_is_queued_once_with_the_edit(self):
        self.post("m1", "How much for brakes on a 2011 Ford Focus?")
        self.draft(1, "m1")
        app.state.read_only = False
        self.addCleanup(setattr, app.state, "read_only", self.read_only)
        with self.login:
            response = self.client.post("/dispatch/1/decide", data={"decision": "approve", "expected_message_id": "m1",
                                                                     "reply_text": "Edited reply"}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        with self.Session() as db:
            first = dispatch.queued_replies(db)
            self.assertEqual([r["text"] for r in first], ["Edited reply"])
            self.assertEqual(dispatch.queued_replies(db), [])

    def test_declined_dashboard_item_sends_nothing(self):
        self.post("m1", "How much for brakes on a 2011 Ford Focus?")
        self.draft(1, "m1")
        app.state.read_only = False
        self.addCleanup(setattr, app.state, "read_only", self.read_only)
        with self.login:
            response = self.client.post("/dispatch/1/decide", data={"decision": "decline", "expected_message_id": "m1", "reply_text": "No"}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        with self.Session() as db:
            self.assertEqual(dispatch.queued_replies(db), [])

    def owner_action(self, **body):
        return self.client.post("/internal/dispatch/owner-action", json=body, headers=HEADERS).json()

    def test_plain_english_proposal_needs_yes_before_sending(self):
        self.post("m1", "How much for brakes on a 2011 Ford Focus?")
        reply = self.owner_action(action="propose", itemId=1, text="We can see you at 1.")
        self.assertIn("Reply YES 1 to send", reply["ownerReply"])
        self.assertNotIn("customerReply", reply)
        self.assertEqual(self.items()[0].draft_reply, "We can see you at 1.")

    def test_call_only_proposal_does_not_offer_yes_to_send(self):
        data = {**message("call1", "Missed call"), "kind": "call",
                "callOutcome": "missed", "threadMessageId": "none", "recovery": True}
        self.client.post(INTAKE, headers=HEADERS, json=data)
        result = self.owner_action(action="propose", itemId=1, text="What vehicle do you have?")
        self.assertIn("no customer text to verify", result["ownerReply"])
        self.assertNotIn("Reply YES", result["ownerReply"])
        self.assertIsNone(self.items()[0].draft_reply)

    def test_plain_english_done_and_later(self):
        self.post("m1", "How much for brakes on a 2011 Ford Focus?")
        self.assertIn("remind you", self.owner_action(action="later", itemId=1, hours=3)["ownerReply"])
        self.assertIn("Closed #1", self.owner_action(action="done", itemId=1)["ownerReply"])
        self.assertEqual(self.items()[0].status, "closed")

    def test_job_note_replaces_the_generic_next_step(self):
        self.post("m1", "How much for brakes on a 2011 Ford Focus?")
        self.client.post("/internal/dispatch/draft", headers=HEADERS, json={"conversationId": self.items()[0].quo_conversation_id, "messageId": "m1", "body": "Sure", "note": "Wants brake price. Next: quote it."})
        self.assertEqual(self.items()[0].proposed_action, "Wants brake price. Next: quote it.")

    def test_burst_of_texts_becomes_one_alert(self):
        self.post("m1", "How much for brakes on a 2011 Ford Focus?")
        self.draft(1, "m1")
        alerts = lambda when: [m for m in self.alert(when) if m["key"].startswith("alert")]
        self.assertEqual(alerts(datetime.now(AZ) + timedelta(seconds=5)), [])
        self.assertEqual(len(alerts(datetime.now(AZ) + timedelta(seconds=40))), 1)

    def test_a_question_gets_a_read_only_snapshot(self):
        self.post("m1", "2013 Ford Fusion fuel leak")
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            reply = self.owner_text("o1", "any task?")
        self.assertEqual(reply["ownerQuestion"], "any task?")
        self.assertEqual(reply["snapshot"]["waitingOnYou"][0]["id"], 1)
        self.assertNotIn("customerReply", reply)
        self.assertEqual(self.items()[0].status, "needs_owner")

    def test_owner_commands_parse(self):
        self.assertEqual(parse_owner_command("Yes 12"), ("approve", 12))
        self.assertEqual(parse_owner_command("no #7."), ("decline", 7))
        self.assertEqual(parse_owner_command("y"), ("approve", None))
        self.assertEqual(parse_owner_command("OPEN"), ("list", None))
        self.assertEqual(parse_owner_command("done 5, 9 #10"), ("done", [5, 9, 10]))
        self.assertEqual(parse_owner_command("later 5"), ("later", 5, 120))
        self.assertEqual(parse_owner_command("LATER 5 4"), ("later", 5, 240))
        self.assertEqual(parse_owner_command("later 5 30 min"), ("later", 5, 30))
        self.assertIsNone(parse_owner_command("done with that one yet?"))
        self.assertEqual(parse_owner_command("Edit #4 On my way"), ("edit", 4, "On my way"))
        self.assertIsNone(parse_owner_command("yes I think so but call them"))

    def test_reasons_are_stored_as_json(self):
        self.post("m1", "How much for brakes on a 2011 Ford Focus?")
        self.assertEqual(json.loads(self.items()[0].approval_reasons), ["unverified_estimate"])


    def _fusion_sourcing_setup(self, duplicate_ro=False):
        with self.Session() as db:
            vehicle = Vehicle(customer_id=1, year=2013, make="Ford", model="Fusion")
            db.add(vehicle)
            db.flush()
            db.add(RepairOrder(customer_id=1, vehicle_id=vehicle.id, status="diagnosing",
                               concern="Customer requests tank replacement"))
            if duplicate_ro:
                db.add(RepairOrder(customer_id=1, vehicle_id=vehicle.id, status="waiting_parts"))
            db.commit()
        self.post("m-fusion", "I need a fuel tank for my 2013 Ford Fusion.")
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.owner_text("o-fusion-cost", "add it to the estimate")
        return {
            "action": "part_cost", "itemId": 1, "ownerPhone": OWNER,
            "ownerMessageId": "o-fusion-cost", "partDescription": "fuel tank",
            "unitCost": 81.83, "eta": "Thursday",
            "evidence": "I sourced the tank for the Ford Fusion for $81.83 my cost, pickup around Thursday.",
        }

    def _save_fusion_cost(self, body):
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            return self.client.post("/internal/dispatch/owner-action", json=body, headers=HEADERS)

    def test_owner_sms_stages_private_parts_cost_not_a_customer_estimate(self):
        body = self._fusion_sourcing_setup()
        response = self._save_fusion_cost(body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("private sourcing cost", response.json()["ownerReply"])
        self.assertIn("No customer quote or message sent", response.json()["ownerReply"])
        with self.Session() as db:
            part = db.query(PartsOrder).one()
            self.assertEqual(part.status, "sourcing")
            self.assertEqual(part.cost, 81.83)
            self.assertIn("unconfirmed", part.description)
            self.assertEqual(db.query(LineItem).count(), 0)
            self.assertEqual(db.query(DispatchOutbound).count(), 0)
            review = db.query(DispatchItem).filter(DispatchItem.category == "estimate_pricing").one()
            self.assertEqual(review.customer_id, 1)
            self.assertIsNone(review.draft_reply)
            self.assertIn("selling price", review.proposed_action)
        again = self._save_fusion_cost(body)
        self.assertIn("Already recorded", again.json()["ownerReply"])
        with self.Session() as db:
            self.assertEqual(db.query(PartsOrder).count(), 1)
            self.assertEqual(db.query(DispatchItem).count(), 2)

    def test_owner_sms_cannot_guess_ambiguous_ro_or_invent_source_cost(self):
        body = self._fusion_sourcing_setup(duplicate_ro=True)
        ambiguous = self._save_fusion_cost(body)
        self.assertIn("exact RO number", ambiguous.json()["ownerReply"])
        with self.Session() as db:
            self.assertEqual(db.query(PartsOrder).count(), 0)
        body["evidence"] = "I bought a tank for $81.83 but don't know the car."
        missing = self._save_fusion_cost(body)
        self.assertIn("verify", missing.json()["ownerReply"])
        with self.Session() as db:
            self.assertEqual(db.query(PartsOrder).count(), 0)

    def test_owner_sms_part_cost_requires_verified_owner_identity_and_event(self):
        body = self._fusion_sourcing_setup()
        wrong_owner = self._save_fusion_cost({**body, "ownerPhone": "+16025550188"})
        self.assertEqual(wrong_owner.status_code, 403)
        missing_event = self._save_fusion_cost({**body, "ownerMessageId": "never-arrived"})
        self.assertIn("Could not verify", missing_event.json()["ownerReply"])
        with self.Session() as db:
            self.assertEqual(db.query(PartsOrder).count(), 0)


    def test_owner_can_stage_non_billable_quote_after_explicit_retail_price_and_labor(self):
        source = self._fusion_sourcing_setup()
        self.assertEqual(self._save_fusion_cost(source).status_code, 200)
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.owner_text("o-quote-1", "RO #1: customer part price $155; labor 1.0 hr shop")
        payload = {
            "action": "quote_part", "ownerPhone": OWNER, "ownerMessageId": "o-quote-1",
            "roId": 1, "partPrice": 155, "laborHours": 1.0, "rateType": "shop",
            "evidence": "RO #1: customer part price $155; labor 1.0 hr shop",
        }
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            first = self.client.post("/internal/dispatch/owner-action", headers=HEADERS, json=payload)
            second = self.client.post("/internal/dispatch/owner-action", headers=HEADERS, json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertIn("PENDING", first.json()["ownerReply"])
        self.assertIn("already saved", second.json()["ownerReply"])
        with self.Session() as db:
            lines = db.query(LineItem).order_by(LineItem.item_type).all()
            self.assertEqual(len(lines), 2)
            labor = next(li for li in lines if li.item_type == "labor")
            part = next(li for li in lines if li.item_type == "part")
            self.assertEqual((part.unit_price, labor.quantity, labor.unit_price), (155, 1.0, 150.0))
            self.assertEqual((part.approval, labor.approval), ("pending", "pending"))
            self.assertFalse(labor.billable)
            self.assertFalse(part.billable)
            self.assertEqual(db.query(DispatchOutbound).count(), 0)
            self.assertEqual(db.query(PartsOrder).one().cost, 81.83)

    def test_quote_refuses_private_cost_and_unverified_price_instructions(self):
        self._fusion_sourcing_setup()
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.owner_text("o-quote-2", "RO #1 quote")
        base = {
            "action": "quote_part", "ownerPhone": OWNER, "ownerMessageId": "o-quote-2",
            "roId": 1, "partPrice": 155, "laborHours": 1, "rateType": "shop",
            "evidence": "RO #1: customer part price $155; labor 1 hr shop",
        }
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            missing_source = self.client.post("/internal/dispatch/owner-action", headers=HEADERS, json=base)
        self.assertIn("verified sourcing", missing_source.json()["ownerReply"])
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            leaking = self.client.post("/internal/dispatch/owner-action", headers=HEADERS,
                json={**base, "evidence": "RO #1: my cost $81.83; customer part price $155; labor 1 hr shop"})
        self.assertIn("private cost", leaking.json()["ownerReply"])
        with self.Session() as db:
            self.assertEqual(db.query(LineItem).count(), 0)


    def test_verified_owner_sms_queues_link_only_after_live_customer_thread(self):
        self.assertEqual(self._save_fusion_cost(self._fusion_sourcing_setup()).status_code, 200)
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.owner_text("o-quote-link", "RO #1: customer part price $155; labor 1 hr shop")
            quote = self.client.post("/internal/dispatch/owner-action", headers=HEADERS,
                json={"action": "quote_part", "ownerPhone": OWNER, "ownerMessageId": "o-quote-link",
                      "roId": 1, "partPrice": 155, "laborHours": 1, "rateType": "shop",
                      "evidence": "RO #1: customer part price $155; labor 1 hr shop"})
            self.assertEqual(quote.status_code, 200)
            self.owner_text("o-approve-link", "prepare approval RO #1 fitment verified")
            prepare = {"action": "prepare_link", "ownerPhone": OWNER,
                       "ownerMessageId": "o-approve-link", "roId": 1,
                       "evidence": "prepare approval RO #1 fitment verified"}
            first = self.client.post("/internal/dispatch/owner-action", headers=HEADERS, json=prepare)
            self.assertEqual(first.json()["customerThreadPhone"], "+16025550100")
            with self.Session() as db:
                self.assertEqual(db.query(DispatchItem).filter(
                    DispatchItem.category == "approval_link").count(), 0)
            staged = self.client.post("/internal/dispatch/owner-action", headers=HEADERS,
                json={**prepare, "customerMessageId": "customer-quo-message-1"})
            self.assertEqual(staged.status_code, 200, staged.text)
            self.assertIn("Nothing sent", staged.json()["ownerReply"])
            again = self.client.post("/internal/dispatch/owner-action", headers=HEADERS,
                json={**prepare, "customerMessageId": "customer-quo-message-1"})
            self.assertIn("already has approval item", again.json()["ownerReply"])
        with self.Session() as db:
            item = db.query(DispatchItem).filter(DispatchItem.category == "approval_link").one()
            self.assertEqual(item.status, "needs_owner")
            self.assertEqual(item.last_message_id, "customer-quo-message-1")
            ro = db.get(RepairOrder, 1)
            # Approval texts open the private Vehicle Status page first (main since PR #127).
            self.assertIn(f"/status/{ro.public_token}", item.draft_reply)
            self.assertNotIn("/sign/ro/", item.draft_reply)
            self.assertNotIn("81.83", item.draft_reply)
            self.assertEqual(db.query(DispatchOutbound).count(), 0)
            self.assertEqual(ro.status, "waiting_approval")
            review = db.query(DispatchItem).filter(DispatchItem.category == "estimate_pricing").one()
            self.assertEqual(review.status, "closed")

    def test_fitment_attestation_and_complete_pricing_required_for_link(self):
        self._fusion_sourcing_setup()
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.owner_text("o-approve-early", "prepare approval RO #1 fitment verified")
            request = {"action": "prepare_link", "ownerPhone": OWNER,
                       "ownerMessageId": "o-approve-early", "roId": 1,
                       "evidence": "prepare approval RO #1 fitment verified",
                       "customerMessageId": "customer-quo-message"}
            no_price = self.client.post("/internal/dispatch/owner-action", headers=HEADERS, json=request)
            self.assertIn("incomplete", no_price.json()["ownerReply"])
            no_fitment = self.client.post("/internal/dispatch/owner-action", headers=HEADERS,
                json={**request, "evidence": "prepare approval RO #1"})
            self.assertIn("fitment", no_fitment.json()["ownerReply"])
        with self.Session() as db:
            self.assertEqual(db.query(DispatchItem).filter(
                DispatchItem.category == "approval_link").count(), 0)


    def test_changed_supplier_cost_cannot_silently_change_existing_quote(self):
        body = self._fusion_sourcing_setup()
        self._save_fusion_cost(body)
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.owner_text("o-initial-quote", "RO #1 customer part price $155 labor 1 hr shop")
            initial = self.client.post("/internal/dispatch/owner-action", headers=HEADERS,
                json={"action": "quote_part", "ownerPhone": OWNER, "ownerMessageId": "o-initial-quote",
                      "roId": 1, "partPrice": 155, "laborHours": 1, "rateType": "shop",
                      "evidence": "RO #1 customer part price $155 labor 1 hr shop"})
            self.assertIn("PENDING", initial.json()["ownerReply"])
            self.owner_text("o-new-cost", "Now the tank is $90.00 my cost for Ford Fusion")
        updated = self._save_fusion_cost({
            **body, "ownerMessageId": "o-new-cost", "unitCost": 90.00,
            "evidence": "Now the tank is $90.00 my cost for Ford Fusion",
        })
        self.assertIn("estimate line already exists", updated.json()["ownerReply"])
        with self.Session() as db:
            self.assertEqual(db.query(PartsOrder).one().cost, 81.83)


    def test_direct_owner_ro_cost_command_works_without_open_customer_queue_item(self):
        with self.Session() as db:
            v = Vehicle(customer_id=1, year=2013, make="Ford", model="Fusion")
            db.add(v)
            db.flush()
            db.add(RepairOrder(customer_id=1, vehicle_id=v.id, status="diagnosing"))
            db.commit()
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.owner_text("o-direct", "RO #1: add fuel tank for $81.83 my cost, pickup Thursday")
            data = {"action": "part_cost", "ownerPhone": OWNER, "ownerMessageId": "o-direct",
                    "roId": 1, "partDescription": "fuel tank", "unitCost": 81.83, "eta": "Thursday",
                    "evidence": "RO #1: add fuel tank for $81.83 my cost, pickup Thursday"}
            accepted = self.client.post("/internal/dispatch/owner-action", headers=HEADERS, json=data)
            again = self.client.post("/internal/dispatch/owner-action", headers=HEADERS, json=data)
        self.assertIn("Saved fuel tank to RO #1", accepted.json()["ownerReply"])
        self.assertIn("Already recorded", again.json()["ownerReply"])
        with self.Session() as db:
            self.assertEqual(db.query(PartsOrder).one().cost, 81.83)
            self.assertEqual(db.query(DispatchItem).count(), 1)
            self.assertEqual(db.query(LineItem).count(), 0)
            self.assertEqual(db.query(DispatchOutbound).count(), 0)


    def test_queued_customer_approval_link_freezes_price_until_manual_reissue(self):
        self._save_fusion_cost(self._fusion_sourcing_setup())
        with patch.object(dispatch, "OWNER_PHONE", OWNER):
            self.owner_text("owner-first-price", "RO #1: customer part price $155; labor 1 hr shop")
            original = {"action": "quote_part", "ownerPhone": OWNER,
                        "ownerMessageId": "owner-first-price", "roId": 1,
                        "partPrice": 155, "laborHours": 1, "rateType": "shop",
                        "evidence": "RO #1: customer part price $155; labor 1 hr shop"}
            first = self.client.post("/internal/dispatch/owner-action", headers=HEADERS, json=original)
            self.assertIn("PENDING", first.json()["ownerReply"])
            self.owner_text("owner-fitment", "prepare approval RO #1 fitment verified")
            prep = self.client.post("/internal/dispatch/owner-action", headers=HEADERS, json={
                "action": "prepare_link", "ownerPhone": OWNER,
                "ownerMessageId": "owner-fitment", "roId": 1,
                "evidence": "prepare approval RO #1 fitment verified",
                "customerMessageId": "customer-latest-quo-id",
            })
            self.assertIn("Nothing sent", prep.json()["ownerReply"])
            self.owner_text("owner-reprice", "RO #1: customer part price $180; labor 1 hr shop")
            change = self.client.post("/internal/dispatch/owner-action", headers=HEADERS,
                json={**original, "ownerMessageId": "owner-reprice", "partPrice": 180,
                      "evidence": "RO #1: customer part price $180; labor 1 hr shop"})
        self.assertIn("approval link history", change.json()["ownerReply"])
        with self.Session() as db:
            prices = [li.unit_price for li in db.query(LineItem).filter(
                LineItem.repair_order_id == 1).all()]
            self.assertIn(155, prices)
            self.assertNotIn(180, prices)


if __name__ == "__main__":
    unittest.main()
