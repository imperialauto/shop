"""Mobile visit taps (On the way, I'm here, In progress, Done), Quo call links and the draft buttons.
Synthetic SQLite; nothing is sent and Quo is never called."""
import unittest
from unittest.mock import patch
import fixture_environment  # noqa

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import business_settings, mobile_visits, pickup_texts, quo_calls, reply_drafts
from app.database import Base, get_db
from app.dispatch_model import DispatchItem, DispatchOutbound
from app.main import app
from app.models import Customer, LineItem, RepairOrder, User, Vehicle
from app.routes.dispatch import queued_replies


def thread(messages):
    return lambda path, phone: ({"messages": messages}, None)


class MobileVisitTests(unittest.TestCase):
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
        self.client = TestClient(app)
        with self.Session() as db:
            db.add_all([User(id=1, username="owner", password_hash="x", role="owner"),
                        User(id=2, username="tech", password_hash="x", role="tech"),
                        Customer(id=1, first_name="TEST", last_name="ONLY", phone="(623) 555-0100"),
                        Vehicle(id=1, customer_id=1, year=2015, make="Ford", model="Focus"),
                        RepairOrder(id=7, customer_id=1, vehicle_id=1, status="approval_received")])
            db.commit()
        business_settings.clear_cache()
        self.user = 1
        for target in ("app.routes.dispatch.get_current_user", "app.routes.mobile_visits.get_current_user"):
            login = patch(target, side_effect=lambda request, db: db.get(User, self.user))
            login.start()
            self.addCleanup(login.stop)
        bridge = patch("app.customer_file._bridge", side_effect=thread([{"id": "AC1"}, {"id": "AC9"}]))
        self.bridge = bridge.start()
        self.addCleanup(bridge.stop)

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        business_settings.clear_cache()
        self.engine.dispose()

    def step(self, step, action="mark", **form):
        return self.client.post("/ro/7/mobile-step", data={"step": step, "action": action, **form},
                                follow_redirects=False)

    def test_mark_only_records_time_and_texts_nobody(self):
        response = self.step("on_the_way")
        self.assertEqual(response.status_code, 303)
        self.assertIn("mobile_done=on_the_way", response.headers["location"])
        with self.Session() as db:
            ro = db.get(RepairOrder, 7)
            state = mobile_visits.state(db, ro)
            self.assertTrue(state["mobile"])
            self.assertEqual(state["step"], "on_the_way")
            self.assertEqual(state["next"], "here")
            self.assertIn("on_the_way", state["times"])
            self.assertEqual(db.query(DispatchOutbound).count(), 0)

    def test_mark_and_text_queues_once_against_the_newest_message(self):
        response = self.step("here", action="text", text="Hi, I'm out front.\n- Jae")
        self.assertIn("texted=1", response.headers["location"])
        with self.Session() as db:
            replies = queued_replies(db)
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["messageId"], "AC9")
        self.assertEqual(replies[0]["phone"], "+16235550100")
        self.assertIn("I'm out front", replies[0]["text"])

    def test_status_text_does_not_close_a_waiting_question(self):
        with self.Session() as db:
            db.add(DispatchItem(quo_conversation_id="CN1", customer_phone="+16235550100", status="needs_owner",
                                summary="How much longer?", last_message_id="AC9"))
            db.commit()
        self.step("in_progress", action="text")
        with self.Session() as db:
            waiting = db.query(DispatchItem).filter(DispatchItem.summary == "How much longer?").one()
            self.assertEqual(waiting.status, "needs_owner")

    def test_in_progress_moves_the_job_when_its_rules_allow(self):
        response = self.step("in_progress")
        self.assertIn("job_note=", response.headers["location"])  # nothing approved yet: job stays put
        with self.Session() as db:
            self.assertEqual(db.get(RepairOrder, 7).status, "approval_received")
            db.add(LineItem(repair_order_id=7, description="Brake pads", approval="approved"))
            db.commit()
        self.step("in_progress")
        with self.Session() as db:
            self.assertEqual(db.get(RepairOrder, 7).status, "in_progress")

    def test_no_text_when_the_thread_cannot_be_checked(self):
        self.bridge.side_effect = lambda path, phone: (None, "down")
        response = self.step("done", action="text")
        self.assertNotIn("texted=1", response.headers["location"])
        self.assertIn("text_note=", response.headers["location"])
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).count(), 0)
            self.assertEqual(mobile_visits.state(db, db.get(RepairOrder, 7))["step"], "done")

    def test_tech_can_mark_but_not_text(self):
        self.user = 2
        response = self.step("here", action="text")
        self.assertEqual(response.status_code, 303)
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).count(), 0)

    def test_toggle_and_board_stage(self):
        self.client.post("/ro/7/mobile", data={"on": "1"})
        self.step("here")
        with self.Session() as db:
            ro = db.get(RepairOrder, 7)
            self.assertEqual(mobile_visits.board_stage(db, ro), "On site")
        self.client.post("/ro/7/mobile", data={"on": ""})
        with self.Session() as db:
            ro = db.get(RepairOrder, 7)
            self.assertFalse(mobile_visits.state(db, ro)["mobile"])
            self.assertIsNone(mobile_visits.board_stage(db, ro))

    def test_mobile_jobs_skip_the_pickup_text(self):
        self.step("done")
        with self.Session() as db:
            self.assertIsNone(pickup_texts.queue(db, db.get(RepairOrder, 7)))

    def test_default_texts_are_signed_and_say_no_prices(self):
        with self.Session() as db:
            ro = db.get(RepairOrder, 7)
            for step in mobile_visits.TEXT_STEPS:
                words = mobile_visits.default_text(ro, step)
                self.assertTrue(words.endswith("\n- Jae"))
                self.assertNotIn("$", words)
            self.assertIn("about 20 minutes", mobile_visits.default_text(ro, "on_the_way", 20))
            self.assertIn("2015 Ford Focus", mobile_visits.default_text(ro, "done"))

    def test_unknown_step_is_refused(self):
        self.assertEqual(self.step("teleport").status_code, 422)


class QuoCallTests(unittest.TestCase):
    def test_call_link_keeps_tel_and_adds_quo_app_link(self):
        attrs = str(quo_calls.call_attrs("(623) 555-0100"))
        self.assertIn('href="tel:+16235550100"', attrs)
        self.assertIn("openphone://dial?number=%2B16235550100&amp;from=%2B14809144144&amp;action=call", attrs)

    def test_off_setting_gives_plain_phone_links(self):
        with patch("app.business_settings.raw", return_value="off"):
            self.assertNotIn("data-quo-call", str(quo_calls.call_attrs("(623) 555-0100")))

    def test_bad_number_gets_no_quo_link(self):
        self.assertNotIn("data-quo-call", str(quo_calls.call_attrs("555")))


class DraftTests(unittest.TestCase):
    def test_ai_draft_falls_back_without_ai(self):
        with patch("app.reply_drafts.ai_configured", return_value=False):
            result = reply_drafts.ai_draft({"customer": {"name": "TEST"}, "messages": []})
        self.assertTrue(result.text)


if __name__ == "__main__":
    unittest.main()


import test_job_flow  # noqa: E402
from app import customer_file  # noqa: E402


class JobPageTests(test_job_flow.JobFlowTests):
    def test_job_page_shows_mobile_buttons_after_turning_it_on(self):
        page = self.owner.get("/ro/3").text
        self.assertIn("Make this a mobile job", page)
        self.assertNotIn("and text</button>", page)
        self.owner.post("/ro/3/mobile", data={"on": "1"})
        page = self.owner.get("/ro/3").text
        for words in ("On the way and text", "I&#39;m here and text", "In progress only", "Done and text",
                      "Offer Snap Finance", "data-eta-minutes", "Clean up", "Back at shop"):
            self.assertIn(words, page)
        self.assertIn("2009 Chevrolet Impala", page)

    def test_tech_sees_mark_only(self):
        self.owner.post("/ro/3/mobile", data={"on": "1"})
        page = self.tech.get("/ro/3").text
        self.assertIn("Your login marks the job", page)
        self.assertNotIn("and text</button>", page)

    def test_tap_from_the_page_queues_one_text(self):
        thread = lambda path, phone: ({"messages": [{"id": "AC5"}]}, None)  # noqa: E731
        with patch.object(customer_file, "_bridge", thread):
            response = self.owner.post("/ro/3/mobile-step", data={"step": "on_the_way", "action": "text"})
        self.assertIn("texted=1", response.headers["location"])
        page = self.owner.get(response.headers["location"]).text
        self.assertIn("Marked On the way", page)
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).count(), 1)


class PortToPortTests(MobileVisitTests):
    """Runs with the same setup; the inherited tests run again here, which is fine and cheap."""
    def test_port_to_port_times_and_back_at_shop_texts_nobody(self):
        from datetime import datetime, timezone
        with self.Session() as db:
            ro = db.get(RepairOrder, 7)
            for step, hour, minute in (("on_the_way", 16, 0), ("here", 16, 25), ("done", 17, 45), ("back", 18, 10)):
                mobile_visits.record(db, ro, step, "jae", datetime(2026, 11, 29, hour, minute, tzinfo=timezone.utc))
            db.commit()
            port = mobile_visits.state(db, ro)["port"]
        self.assertEqual(port, {"out": 25, "on_site": 80, "back": 25, "total": 130, "travel": 50})
        response = self.step("back", action="text")
        self.assertNotIn("texted=1", response.headers["location"])
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).count(), 0)
            self.assertIsNone(mobile_visits.board_stage(db, db.get(RepairOrder, 7)))

    def test_back_at_shop_works_after_pickup_and_times_are_kept(self):
        self.step("on_the_way")
        with self.Session() as db:
            db.get(RepairOrder, 7).status = "delivered"
            db.commit()
        self.assertEqual(self.step("here").status_code, 409)
        self.assertEqual(self.step("back").status_code, 303)
        with self.Session() as db:
            times = mobile_visits.state(db, db.get(RepairOrder, 7))["times"]
        self.assertIn("on_the_way", times)
        self.assertIn("back", times)

    def test_undo_clears_only_the_latest_tap(self):
        self.step("on_the_way")
        self.step("here")
        response = self.client.post("/ro/7/mobile-undo", follow_redirects=False)
        self.assertIn("mobile_undone=here", response.headers["location"])
        with self.Session() as db:
            state = mobile_visits.state(db, db.get(RepairOrder, 7))
        self.assertEqual(state["step"], "on_the_way")
        self.assertNotIn("here", state["times"])
        self.assertIn("on_the_way", state["times"])

    def test_uhaul_names_map_to_the_same_times(self):
        self.assertEqual(set(mobile_visits.UHAUL_STEP.values()) - set(mobile_visits.STEPS), set())


class PortToPortPageTests(test_job_flow.JobFlowTests):
    def test_page_shows_port_to_port(self):
        self.owner.post("/ro/3/mobile-step", data={"step": "on_the_way", "action": "mark"})
        page = self.owner.get("/ro/3").text
        self.assertIn("Port to port:", page)
        self.assertIn("Undo last tap", page)
