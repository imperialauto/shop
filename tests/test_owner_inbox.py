"""Questions for you shows everything waiting on the owner, not only Claude's questions. Made-up data only."""
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx

from test_agent_api import _Setup

from app import change_review, database, owner_inbox, owner_questions, security_controls, suggestions
from app.dispatch_model import DispatchItem, DispatchOutbound
from app.imperial_task_model import PERSONAL_CATEGORY, ImperialTask

SHA = "a" * 40
NOW = datetime.now(timezone.utc)


def fake_changes():
    def change(number, title, checks):
        return {"number": number, "title": title, "url": "", "draft": True, "branch": f"b{number}", "sha": SHA,
                "updated_at": NOW - timedelta(hours=3), "summary": f"Summary for {title}", "checks": checks}
    return {"changes": [change(901, "Make-believe ready change", "passed"),
                        change(902, "Make-believe running change", "running")],
            "merged": [], "error": None, "fetched_at": NOW, "repo": "example/shop"}


class InboxTests(_Setup):
    def setUp(self):
        super().setUp()
        self.tasks_env = patch.dict(os.environ, {"IMPERIAL_TASKS_ENABLED": "true"})
        self.tasks_env.start()
        change_review.clear_cache()
        self.fetch = patch.object(change_review, "fetch", side_effect=lambda force=False: fake_changes())
        self.fetch.start()
        self.reviews = patch.object(security_controls, "review_status", return_value=[])
        self.reviews.start()
        owner_inbox._count_cache.clear()

    def tearDown(self):
        self.fetch.stop()
        self.reviews.stop()
        self.tasks_env.stop()
        change_review.clear_cache()
        super().tearDown()

    def seed_sends(self):
        with self.Session() as db:
            db.add(DispatchItem(id=7, quo_conversation_id="conv-fake", customer_phone="+15550100", last_message_id="m-fake", summary="Pretend customer asked about a deposit"))
            db.add_all([
                DispatchOutbound(id=11, dedupe_key="dashboard:7:a", kind="dashboard_reply", status="failed", item_id=7),
                DispatchOutbound(id=12, dedupe_key="reply:7:b", kind="customer", status="skipped"),
                DispatchOutbound(id=13, dedupe_key="reply:7:c", kind="customer", status="sent"),
                DispatchOutbound(id=14, dedupe_key="alert:7:d", kind="owner_nudge", status="failed"),
                DispatchOutbound(id=15, dedupe_key="reply:7:e", kind="customer", status="failed",
                                 created_at=NOW - timedelta(days=30)),
            ])
            db.commit()

    def test_page_lists_every_kind_waiting_on_him(self):
        self.seed_sends()
        with self.Session() as db:
            suggestions.add(db, "claude", "Pretend idea to approve", "Because it saves time")
            owner_questions.ask(db, "claude", "Should I book the pretend Prius Tuesday?")
        page = self.sign_in().get("/questions")
        self.assertEqual(page.status_code, 200)
        text = page.text
        for expected in ("Should I book the pretend Prius Tuesday?", "Pretend idea to approve",
                         "Make-believe ready change", "Pretend customer asked about a deposit"):
            self.assertIn(expected, text)
        waiting = text[text.index('id="waiting"'):text.index('id="in-progress"')]
        self.assertNotIn("Make-believe running change", waiting)  # running checks: In progress, not waiting
        self.assertIn("Make-believe running change", text[text.index('id="in-progress"'):])
        # customer texts only: the sent one, the owner alert and the month-old one stay off
        self.assertIn('action="/alerts/handled/11"', text)
        self.assertIn('action="/alerts/handled/12"', text)
        for left_out in ("/alerts/handled/13", "/alerts/handled/14", "/alerts/handled/15"):
            self.assertNotIn(left_out, text)
        self.assertIn('<span class="pill">5</span>', waiting)  # 1 question + 1 idea + 1 change + 2 texts

    def test_mark_handled_clears_it_and_sends_nothing(self):
        self.seed_sends()
        owner = self.sign_in()
        done = owner.post("/alerts/handled/11", data={"back": "/questions"})
        self.assertEqual(done.status_code, 303)
        self.assertTrue(done.headers["location"].startswith("/questions?done=send"))
        self.assertNotIn('action="/alerts/handled/11"', owner.get("/questions").text)
        from app import send_failures
        with self.Session() as db:
            self.assertIn(11, send_failures._handled(db))  # Needs you clears it too
        # marked from Needs you instead: it leaves Questions for you as well
        self.assertEqual(owner.post("/dashboard/send-failures/12/handled").status_code, 303)
        self.assertNotIn('action="/alerts/handled/12"', owner.get("/questions").text)
        with self.Session() as db:
            self.assertEqual(db.get(DispatchOutbound, 11).status, "failed")  # the send row itself is untouched
        self.assertEqual(owner.post("/alerts/handled/13").status_code, 404)  # a sent text can't be marked
        self.assertEqual(self.sign_in("office").post("/alerts/handled/14").status_code, 403)

    def test_approving_an_idea_from_here_moves_it_to_in_progress(self):
        with self.Session() as db:
            row, _ = suggestions.add(db, "claude", "Pretend idea to approve", "Because it saves time")
            sid = row.id
        owner = self.sign_in()
        went = owner.post(f"/suggestions/{sid}", data={"move": "approve", "back": "/questions"})
        self.assertEqual(went.status_code, 303)
        self.assertTrue(went.headers["location"].startswith("/questions?done=suggestion"))
        text = owner.get("/questions").text
        self.assertIn("Pretend idea to approve", text[text.index('id="in-progress"'):])
        self.assertNotIn(f'action="/suggestions/{sid}"', text)
        # the Suggestions page still goes back to itself
        with self.Session() as db:
            other, _ = suggestions.add(db, "claude", "Second pretend idea", "Just a test")
            other_id = other.id
        again = owner.post(f"/suggestions/{other_id}", data={"move": "pass"})
        self.assertEqual(again.status_code, 303, again.text)
        self.assertTrue(again.headers["location"].startswith("/suggestions?"))

    def test_approving_a_change_from_here_records_only_his_yes(self):
        owner = self.sign_in()
        went = owner.post("/changes/901", data={"decision": "approved", "sha": SHA, "back": "/questions"})
        self.assertEqual(went.status_code, 303)
        self.assertTrue(went.headers["location"].startswith("/questions?done=change"))
        self.assertEqual(change_review.decisions()["901"]["decision"], "approved")
        text = owner.get("/questions").text
        self.assertNotIn('action="/changes/901"', text)
        self.assertIn("You said yes. Waiting to go live.", text)

    def test_reviews_and_pending_to_dos(self):
        item = security_controls.REVIEW_ITEMS[0]
        self.reviews.stop()
        self.reviews = patch.object(security_controls, "review_status", return_value=[
            {"item": item, "wording": "x", "state": "draft", "done": False, "approval": None, "switched_on": True}])
        self.reviews.start()
        with self.Session() as db:
            db.add(ImperialTask(title="Pretend callback to a customer", source="test", external_id="cb1",
                                category=PERSONAL_CATEGORY, status="open", due_at=NOW + timedelta(days=1)))
            db.add(ImperialTask(title="Pretend overdue thing", source="test", external_id="cb2",
                                category=PERSONAL_CATEGORY, status="open", due_at=NOW - timedelta(days=1)))
            db.commit()
        text = self.sign_in().get("/questions").text
        self.assertIn(item.title, text)
        self.assertIn('href="/settings/security-privacy#review"', text)
        pending = text[text.index('id="pending"'):]
        self.assertIn("Pretend callback to a customer", pending)
        self.assertIn("Until ", pending)
        self.assertNotIn("Pretend overdue thing", pending)

    def test_answered_question_shows_in_progress_until_claude_picks_it_up(self):
        with self.Session() as db:
            task, _ = owner_questions.ask(db, "claude", "Pretend question for the owner?")
            qid = task.id
        owner = self.sign_in()
        owner.post(f"/questions/{qid}", data={"answer": "Yes"})
        text = owner.get("/questions").text
        self.assertIn("You said: Yes. Claude is picking it up.", text[text.index('id="in-progress"'):])
        with self.Session() as db:
            owner_questions.pick_up(db, owner_questions.find(db, qid), "claude")
        text = owner.get("/questions").text
        self.assertIn("Claude has it", text)
        self.assertNotIn("Claude is picking it up", text)

    def test_menu_count_and_nothing_waiting(self):
        self.fetch.stop()
        self.fetch = patch.object(change_review, "fetch", return_value={"changes": [], "merged": [], "error": None,
                                                                         "fetched_at": NOW, "repo": "example/shop"})
        self.fetch.start()
        owner = self.sign_in()
        self.assertIn("Nothing waiting on you. Nice.", owner.get("/questions").text)
        self.seed_sends()
        owner_inbox._count_cache.clear()
        with patch.object(database, "SessionLocal", self.Session):
            home = owner.get("/dashboard").text
        self.assertIn('aria-label="2 waiting"', home)
        self.assertNotIn("waiting\">", self.sign_in("office").get("/dashboard").text)

    def test_count_never_waits_on_github(self):
        self.fetch.stop()
        boom = patch.object(change_review, "_get", side_effect=httpx.ConnectError("no network in tests"))
        boom.start()
        try:
            with self.Session() as db:
                with patch.object(change_review, "fetch", side_effect=AssertionError("count must not fetch")):
                    self.assertEqual(owner_inbox.count(db), 0)
        finally:
            boom.stop()
            self.fetch.start()

    def test_github_down_still_shows_the_page(self):
        self.fetch.stop()
        change_review.clear_cache()
        with patch.object(change_review, "_get", side_effect=httpx.ConnectError("no network in tests")):
            page = self.sign_in().get("/questions")
        self.fetch.start()
        self.assertEqual(page.status_code, 200)
        self.assertIn("Changes didn", page.text)


class AskedLabelTests(InboxTests):
    def test_bell_says_asked_once(self):
        with self.Session() as db:
            owner_questions.ask(db, "claude", "Pretend bell question?")
        bell = self.sign_in().get("/notifications").text
        self.assertNotIn("ago ago", bell)
        self.assertIn("From Claude · asked just now", bell)


class PreviewSampleTests(_Setup):
    def test_preview_samples_show_and_send_nothing(self):
        from app import preview_seed
        with patch.dict(os.environ, {"IMPERIAL_TASKS_ENABLED": "true"}), \
                patch.object(preview_seed, "preview_mode", return_value=True), \
                patch.object(preview_seed, "SessionLocal", self.Session):
            self.assertEqual(preview_seed.seed_questions(), 1)
            self.assertEqual(preview_seed.seed_questions(), 0)  # only once
            with self.Session() as db:
                now = datetime.now(timezone.utc)
                self.assertEqual(owner_questions.waiting_count(db), 2)
                kinds = sorted(i["kind"] for i in owner_inbox.waiting(db, now) if i["kind"] != "Review")
                self.assertEqual(kinds, ["Suggestion", "Text not sent", "Text not sent"])
                self.assertEqual([i["kind"] for i in owner_inbox.in_progress(db, now)], ["Suggestion"])
                self.assertEqual(len(owner_inbox.pending(db, now)), 1)
                self.assertEqual(db.query(DispatchOutbound).filter(DispatchOutbound.status == "sent").count(), 0)
