"""Suggestions: Claude adds ideas, the owner approves or passes on /suggestions, Claude reads approvals back.

Made-up data only.
"""
import json
import os
from unittest.mock import patch

from test_agent_connector import _Flow

from app import suggestions, task_board
from app.agent_keys import AgentAction
from app.imperial_task_model import SUGGESTION_CATEGORY, ImperialTask
from app.routes import imperial_tasks


class _SuggestionBase(_Flow):
    def setUp(self):
        super().setUp()
        self.tasks_env = patch.dict(os.environ, {"IMPERIAL_TASKS_ENABLED": "true"})
        self.tasks_env.start()
        self.headers, _ = self.connect()

    def tearDown(self):
        self.tasks_env.stop()
        super().tearDown()

    def tool(self, name, **arguments):
        got = self.rpc(self.headers, "tools/call", {"name": name, "arguments": arguments}).json()["result"]
        return json.loads(got["content"][0]["text"]), got["isError"]

    def add(self, title="One-tap Zelle deposit shortcut", **extra):
        extra.setdefault("why", "Logs a Zelle deposit on the job from the iPhone share sheet in two taps.")
        out, error = self.tool("add_suggestion", title=title, **extra)
        self.assertFalse(error, out)
        return out


class SuggestionTests(_SuggestionBase):
    def test_tools_are_listed(self):
        names = {t["name"] for t in self.rpc(self.headers, "tools/list").json()["result"]["tools"]}
        self.assertTrue({"add_suggestion", "list_suggestions", "update_suggestion"} <= names)

    def test_full_loop_add_approve_read_back_build(self):
        made = self.add(effort="small", area="iphone", came_from="Mobile job buttons")
        self.assertTrue(made["created"])
        sid = made["suggestion"]["suggestion_id"]
        self.assertEqual(made["suggestion"]["status"], "suggested")
        self.assertEqual(made["waiting_total"], 1)

        owner = self.sign_in()
        page = owner.get("/suggestions")
        self.assertEqual(page.status_code, 200)
        self.assertIn("One-tap Zelle deposit shortcut", page.text)
        self.assertIn("iPhone shortcut", page.text)
        self.assertIn("Small (a few hours)", page.text)
        self.assertIn("From: Mobile job buttons", page.text)
        self.assertIn('href="/suggestions"', page.text)  # nav link

        tapped = owner.post(f"/suggestions/{sid}", data={"move": "approve", "note": "Make it work on Gio's phone too"})
        self.assertEqual(tapped.status_code, 303)
        self.assertIn("saved=approved", tapped.headers["location"])
        self.assertIn("Waiting for Claude to start", owner.get("/suggestions").text)

        out, _ = self.tool("list_suggestions")
        self.assertEqual([s["suggestion_id"] for s in out["approved_to_build"]], [sid])
        self.assertEqual(out["approved_to_build"][0]["owner_note"], "Make it work on Gio's phone too")
        self.assertEqual(out["waiting_on_owner"], [])

        started, _ = self.tool("update_suggestion", suggestion_id=sid, status="building", note="On a test copy, PR 999")
        self.assertTrue(started["changed"])
        self.assertIn("Claude is building it: On a test copy, PR 999", owner.get("/suggestions").text)
        done, _ = self.tool("update_suggestion", suggestion_id=sid, status="built", note="Live on your okay")
        self.assertEqual(done["suggestion"]["status"], "built")
        self.assertIn("Built in the last 30 days", owner.get("/suggestions").text)
        with self.Session() as db:
            actions = {a.action for a in db.query(AgentAction).all()}
        self.assertTrue({"suggestion_added", "suggestion_building", "suggestion_built"} <= actions)

    def test_passed_idea_is_never_added_again(self):
        sid = self.add("Text-to-pay link after every invoice")["suggestion"]["suggestion_id"]
        self.sign_in().post(f"/suggestions/{sid}", data={"move": "pass"})
        again = self.add("text to pay link, after every invoice!")
        self.assertFalse(again["created"])
        self.assertEqual(again["suggestion"]["status"], "passed")
        self.assertIn("already passed", again["note"])
        out, _ = self.tool("list_suggestions")
        self.assertEqual(out["passed_titles"], ["Text-to-pay link after every invoice"])
        page = self.sign_in().get("/suggestions").text
        self.assertIn("Passed", page)
        self.assertIn("Bring back", page)
        back = self.sign_in().post(f"/suggestions/{sid}", data={"move": "bring_back"})
        self.assertEqual(back.status_code, 303)
        self.assertEqual(self.tool("list_suggestions")[0]["waiting_on_owner"][0]["suggestion_id"], sid)

    def test_claude_cannot_decide_for_him(self):
        sid = self.add()["suggestion"]["suggestion_id"]
        out, error = self.tool("update_suggestion", suggestion_id=sid, status="building")
        self.assertTrue(error)
        out, error = self.tool("update_suggestion", suggestion_id=sid, status="approved")
        self.assertTrue(error)
        out, _ = self.tool("update_suggestion", suggestion_id=sid, status="withdrawn", note="Already done another way")
        self.assertTrue(out["changed"])
        self.assertNotIn("One-tap Zelle", self.sign_in().get("/suggestions").text)
        self.assertEqual(self.sign_in().post(f"/suggestions/{sid}", data={"move": "approve"}).status_code, 422)

    def test_started_idea_cannot_be_passed_from_the_page(self):
        sid = self.add()["suggestion"]["suggestion_id"]
        owner = self.sign_in()
        owner.post(f"/suggestions/{sid}", data={"move": "approve"})
        self.tool("update_suggestion", suggestion_id=sid, status="building")
        self.assertEqual(owner.post(f"/suggestions/{sid}", data={"move": "pass"}).status_code, 422)

    def test_approve_all_and_area_filter(self):
        a = self.add("Leave-the-house shortcut", area="iphone")["suggestion"]["suggestion_id"]
        b = self.add("Cancel the unused Railway services", area="costs", why="Three leftover services bill every month.")["suggestion"]["suggestion_id"]
        owner = self.sign_in()
        page = owner.get("/suggestions?area=costs").text
        self.assertIn("Cancel the unused Railway services", page)
        self.assertNotIn("Leave-the-house shortcut", page)
        moved = owner.post("/suggestions/approve-all", data={"ids": [str(a), str(b)]})
        self.assertEqual(moved.status_code, 303)
        out, _ = self.tool("list_suggestions")
        self.assertEqual(sorted(s["suggestion_id"] for s in out["approved_to_build"]), sorted([a, b]))
        self.assertEqual(out["counts"]["approved"], 2)

    def test_owner_only_and_bad_input(self):
        sid = self.add()["suggestion"]["suggestion_id"]
        self.assertEqual(self.sign_in("office").get("/suggestions").status_code, 403)
        self.assertEqual(self.sign_in("office").post(f"/suggestions/{sid}", data={"move": "approve"}).status_code, 403)
        self.assertEqual(self.sign_in().post(f"/suggestions/{sid}", data={"move": "delete"}).status_code, 422)
        self.assertEqual(self.sign_in().post("/suggestions/9999", data={"move": "approve"}).status_code, 404)
        self.assertTrue(self.tool("add_suggestion", title="Hi", why="short")[1])
        self.assertTrue(self.tool("add_suggestion", title="A real title here", why="Long enough why.", effort="huge")[1])

    def test_suggestions_stay_off_the_other_task_lists(self):
        self.add("Zebra-stripe the parts list")
        with self.Session() as db:
            self.assertEqual(db.query(ImperialTask).filter_by(category=SUGGESTION_CATEGORY).count(), 1)
            self.assertEqual(imperial_tasks.owner_dashboard_tasks(db, "owner")["tasks"], [])
            self.assertNotIn("Zebra-stripe", json.dumps(task_board.board(db), default=str))
        self.assertNotIn("Zebra-stripe", self.sign_in().get("/dashboard").text)

    def test_off_when_tasks_are_off(self):
        self.tasks_env.stop()
        try:
            self.assertTrue(self.tool("add_suggestion", title="Some idea title", why="Because it helps a lot.")[1])
            self.assertEqual(self.sign_in().get("/suggestions").status_code, 503)
        finally:
            self.tasks_env.start()


class LiveTableRuleTests(_SuggestionBase):
    """The live table only allows open/in_progress/blocked/done_verified/cancelled (imperial_task_status_ck)."""

    ALLOWED = {"open", "in_progress", "blocked", "done_verified", "cancelled"}

    def statuses(self):
        with self.Session() as db:
            return {t.status for t in db.query(ImperialTask).filter_by(category=SUGGESTION_CATEGORY).all()}

    def test_every_stage_saves_an_allowed_status(self):
        a = self.add("Leave-the-house shortcut")["suggestion"]["suggestion_id"]
        b = self.add("Cancel the unused Railway services")["suggestion"]["suggestion_id"]
        c = self.add("Zebra-stripe the parts list")["suggestion"]["suggestion_id"]
        owner = self.sign_in()
        owner.post(f"/suggestions/{a}", data={"move": "approve"})
        self.tool("update_suggestion", suggestion_id=a, status="building")
        self.assertLessEqual(self.statuses(), self.ALLOWED)
        self.tool("update_suggestion", suggestion_id=a, status="built")
        owner.post(f"/suggestions/{b}", data={"move": "pass"})
        self.tool("update_suggestion", suggestion_id=c, status="withdrawn")
        self.assertLessEqual(self.statuses(), self.ALLOWED)
        out, _ = self.tool("list_suggestions")
        self.assertEqual(out["counts"], {"suggested": 0, "approved": 0, "building": 0, "built": 1, "passed": 1,
                                         "withdrawn": 1})
        self.assertEqual(out["passed_titles"], ["Cancel the unused Railway services"])
        # Approved and building share a table status but stay apart on the list.
        d = self.add("Hey Siri what's next")["suggestion"]["suggestion_id"]
        e = self.add("Hey Siri shop timer")["suggestion"]["suggestion_id"]
        owner.post("/suggestions/approve-all", data={"ids": [str(d), str(e)]})
        self.tool("update_suggestion", suggestion_id=e, status="building")
        out, _ = self.tool("list_suggestions")
        self.assertEqual([s["suggestion_id"] for s in out["approved_to_build"]], [d])
        self.assertEqual([s["suggestion_id"] for s in out["building"]], [e])

    def test_open_suggestions_stay_off_the_owner_task_lists(self):
        self.add("Zebra-stripe the parts list")
        with self.Session() as db:
            self.assertEqual(self.statuses(), {"open"})
            self.assertEqual(imperial_tasks.owner_dashboard_tasks(db, "owner")["tasks"], [])
            self.assertNotIn("Zebra-stripe", json.dumps(task_board.board(db), default=str))


class FingerprintTests(_Flow):
    def test_case_and_punctuation_ignored(self):
        self.assertEqual(suggestions.fingerprint("Text-to-pay link"), suggestions.fingerprint("text to pay  LINK!"))
        self.assertNotEqual(suggestions.fingerprint("Text-to-pay link"), suggestions.fingerprint("Text-to-pay links"))
