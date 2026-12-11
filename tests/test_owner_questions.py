"""Questions for the owner: Claude queues them, he answers on Home or /questions, Claude reads the answer back.

Made-up data only.
"""
import json
import os
import unittest
from unittest.mock import patch

from test_agent_connector import _Flow

from app import change_review, owner_questions
from app.agent_keys import AgentAction
from app.imperial_task_model import QUESTION_CATEGORY, ImperialTask
from app import task_board
from app.routes import imperial_tasks


class OwnerQuestionTests(_Flow):
    def setUp(self):
        super().setUp()
        self.tasks_env = patch.dict(os.environ, {"IMPERIAL_TASKS_ENABLED": "true"})
        self.tasks_env.start()
        self.no_github = patch.object(change_review, "fetch", return_value={"changes": [], "merged": [], "error": None,
                                                                         "fetched_at": None, "repo": "example/shop"})
        self.no_github.start()
        self.headers, _ = self.connect()

    def tearDown(self):
        self.no_github.stop()
        self.tasks_env.stop()
        super().tearDown()

    def tool(self, name, **arguments):
        got = self.rpc(self.headers, "tools/call", {"name": name, "arguments": arguments}).json()["result"]
        return json.loads(got["content"][0]["text"]), got["isError"]

    def ask(self, question="Should I text the Explorer customer the $300-now offer?", **extra):
        out, error = self.tool("ask_owner_question", question=question, **extra)
        self.assertFalse(error, out)
        return out

    def test_tools_are_listed_for_the_connector(self):
        names = {t["name"] for t in self.rpc(self.headers, "tools/list").json()["result"]["tools"]}
        self.assertTrue({"ask_owner_question", "list_owner_questions", "mark_answer_picked_up",
                         "withdraw_owner_question"} <= names)

    def test_full_loop_ask_answer_on_home_read_back_pick_up(self):
        made = self.ask(about="Explorer job #12", options=["Yes", "Not yet"], task_key="task-explorer")
        self.assertTrue(made["created"])
        qid = made["question"]["question_id"]
        self.assertEqual(made["question"]["status"], "waiting_on_owner")

        owner = self.sign_in()
        self.assertEqual(owner.get("/dashboard").status_code, 200)
        bell = owner.get("/notifications")  # questions sit behind the bell, not in the middle of Home
        self.assertEqual(bell.status_code, 200)
        self.assertIn("$300-now offer", bell.text)
        self.assertIn('href="/questions"', bell.text)
        self.assertIn('value="Not yet"', owner.get("/questions").text)

        tapped = owner.post(f"/questions/{qid}", data={"answer": "Yes", "back": "/dashboard"})
        self.assertEqual(tapped.status_code, 303)
        self.assertTrue(tapped.headers["location"].startswith("/dashboard?saved="))
        self.assertNotIn("$300-now offer", owner.get("/notifications").text)  # answered: off the bell

        out, _ = self.tool("list_owner_questions")
        self.assertEqual(out["waiting_on_owner"], [])
        self.assertEqual([a["answer"] for a in out["answers_to_pick_up"]], ["Yes"])
        self.assertEqual(out["answers_to_pick_up"][0]["task_key"], "task-explorer")

        page = owner.get("/questions").text
        self.assertIn("Claude is picking it up", page)
        done, _ = self.tool("mark_answer_picked_up", task_key="task-explorer")
        self.assertTrue(done["changed"])
        self.assertEqual(self.tool("list_owner_questions")[0]["answers_to_pick_up"], [])
        self.assertIn("Claude has it", owner.get("/questions").text)

        # He changes his mind: the new answer goes back to Claude.
        owner.post(f"/questions/{qid}", data={"answer": "Actually wait until Monday"})
        again = self.tool("list_owner_questions")[0]["answers_to_pick_up"]
        self.assertEqual([a["answer"] for a in again], ["Actually wait until Monday"])
        with self.Session() as db:
            actions = {a.action for a in db.query(AgentAction).all()}
        self.assertTrue({"question_asked", "answer_picked_up"} <= actions)

    def test_oldest_first_and_count_on_home(self):
        first = self.ask("Which wallet should pay the AutoZone order?")["question"]["question_id"]
        second = self.ask("Should I book the Prius Tuesday at 2?")["question"]["question_id"]
        out, _ = self.tool("list_owner_questions")
        self.assertEqual([q["question_id"] for q in out["waiting_on_owner"]], [first, second])
        bell = self.sign_in().get("/notifications").text
        self.assertLess(bell.index("AutoZone order"), bell.index("Prius Tuesday"))

    def test_same_question_twice_is_one_and_a_new_one_replaces_the_old(self):
        a = self.ask(task_key="t1")
        b = self.ask(task_key="t1")
        self.assertFalse(b["created"])
        self.assertEqual(a["question"]["question_id"], b["question"]["question_id"])
        c = self.ask("Should I send the Explorer text without a name?", task_key="t1")
        self.assertTrue(c["created"])
        out, _ = self.tool("list_owner_questions")
        self.assertEqual([q["question_id"] for q in out["waiting_on_owner"]], [c["question"]["question_id"]])

    def test_withdraw_takes_it_off_and_it_cannot_be_answered(self):
        qid = self.ask(task_key="t2")["question"]["question_id"]
        out, _ = self.tool("withdraw_owner_question", question_id=qid, reason="He answered on the phone")
        self.assertTrue(out["changed"])
        self.assertEqual(self.tool("list_owner_questions")[0]["waiting_on_owner"], [])
        refused = self.sign_in().post(f"/questions/{qid}", data={"answer": "Yes"})
        self.assertEqual(refused.status_code, 422)

    def test_owner_only_and_needs_an_answer(self):
        qid = self.ask()["question"]["question_id"]
        office_page = self.sign_in("office").get("/questions")  # an office login sees only its own questions
        self.assertEqual(office_page.status_code, 200)
        self.assertNotIn("$300-now offer", office_page.text)
        self.assertNotIn(f'action="/questions/{qid}"', office_page.text)
        self.assertEqual(self.sign_in("office").post(f"/questions/{qid}", data={"answer": "Yes"}).status_code, 403)
        self.assertEqual(self.sign_in().post(f"/questions/{qid}", data={"answer": "  "}).status_code, 422)
        self.assertEqual(self.sign_in().post("/questions/9999", data={"answer": "Yes"}).status_code, 404)
        self.assertNotIn("Questions for you", self.sign_in("office").get("/dashboard").text)
        self.assertNotIn("$300-now offer", self.sign_in("office").get("/notifications").text)

    def test_bad_input_is_refused(self):
        out, error = self.tool("ask_owner_question", question="Pick one", options=["A", "B", "C", "D", "E"])
        self.assertTrue(error)
        out, error = self.tool("ask_owner_question", question="?")
        self.assertTrue(error)

    def test_questions_stay_off_the_other_task_lists(self):
        self.ask(task_key="t3")
        with self.Session() as db:
            self.assertEqual(db.query(ImperialTask).filter_by(category=QUESTION_CATEGORY).count(), 1)
            self.assertEqual(imperial_tasks.owner_dashboard_tasks(db, "owner")["tasks"], [])
            board = task_board.board(db)
            titles = json.dumps(board, default=str)
            self.assertNotIn("Explorer customer", titles)

    def test_off_when_tasks_are_off(self):
        self.tasks_env.stop()
        try:
            out, error = self.tool("ask_owner_question", question="Should I book it?")
            self.assertTrue(error)
            self.assertEqual(self.sign_in().get("/questions").status_code, 503)
            self.assertEqual(self.sign_in().get("/dashboard").status_code, 200)
        finally:
            self.tasks_env.start()


class AgeLabelTests(unittest.TestCase):
    def test_labels(self):
        from datetime import timedelta
        now = owner_questions.utc_now()
        self.assertEqual(owner_questions.age_label(now, now), "just now")
        self.assertEqual(owner_questions.age_label(now - timedelta(hours=3), now), "3 h ago")
        self.assertEqual(owner_questions.age_label(now - timedelta(days=2, hours=1), now), "2 days ago")


if __name__ == "__main__":
    unittest.main()
