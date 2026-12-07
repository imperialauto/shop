"""Staff asking the owner: an office login (Julie) asks from a job, a customer file or the Questions page;
the owner sees it marked with who asked, answers it, and the answer goes back to her, not to Claude.

Made-up data only.
"""
import json
import os
from unittest.mock import patch

from test_agent_api import PASSWORD
from test_agent_connector import _Flow

import app.database
from app import notifications, owner_questions
from app.auth import hash_password
from app.imperial_task_model import ImperialTask
from app.models import Customer, RepairOrder, User, Vehicle


class StaffQuestionTests(_Flow):
    def setUp(self):
        super().setUp()
        self.patches = [patch.dict(os.environ, {"IMPERIAL_TASKS_ENABLED": "true"}),
                        patch.object(app.database, "SessionLocal", self.Session)]
        for p in self.patches:
            p.start()
        owner_questions._owner_cache.clear()
        notifications._count_cache.clear()
        self.headers, _ = self.connect()
        with self.Session() as db:
            db.get(User, 1).full_name = "Jae Sample"
            db.get(User, 2).full_name = "Julie Sample"
            db.add(User(id=3, username="office2", full_name="Robin Test", password_hash=hash_password(PASSWORD), role="office"))
            db.add(User(id=4, username="wrench", password_hash=hash_password(PASSWORD), role="tech"))
            customer = Customer(first_name="Pat", last_name="Sample", phone="+16025550100")
            db.add(customer)
            db.flush()
            vehicle = Vehicle(customer_id=customer.id, year=2016, make="Ford", model="Focus")
            db.add(vehicle)
            db.flush()
            order = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status="in_progress",
                                public_token="made-up-token")
            db.add(order)
            db.commit()
            self.job, self.customer = order.id, customer.id

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        owner_questions._owner_cache.clear()
        notifications._count_cache.clear()
        super().tearDown()

    def tool(self, name, **arguments):
        got = self.rpc(self.headers, "tools/call", {"name": name, "arguments": arguments}).json()["result"]
        return json.loads(got["content"][0]["text"]), got["isError"]

    def julie_asks(self, client, question, back=None, about="", waiting=False):
        r = client.post("/questions/ask", data={"question": question, "about": about, "back": back or "/questions",
                                                "customer_waiting": "1" if waiting else ""})
        self.assertEqual(r.status_code, 303, r.text)
        return r, int(r.headers["location"].split("sent_q=")[1].split("#")[0])

    def test_ask_button_shows_for_office_only_on_job_and_customer_file(self):
        julie, owner, tech = self.sign_in("office"), self.sign_in(), self.sign_in("wrench")
        job = julie.get(f"/ro/{self.job}")
        self.assertEqual(job.status_code, 200)
        self.assertIn('id="ask-owner"', job.text)
        self.assertIn(">Ask Jae</summary>", job.text)  # a visible button, the owner's first name on it
        self.assertIn(f'value="Job #{self.job} · Pat Sample"', job.text)
        self.assertIn(f'name="back" value="/ro/{self.job}"', job.text)
        self.assertIn('action="/questions/ask"', julie.get(f"/customers/{self.customer}").text)
        self.assertNotIn('id="ask-owner"', owner.get(f"/ro/{self.job}").text)
        self.assertNotIn('id="ask-owner"', tech.get(f"/ro/{self.job}").text)
        self.assertIn("Questions for Jae", julie.get("/dashboard").text)  # her menu
        self.assertEqual(owner.post("/questions/ask", data={"question": "Is this mine?"}).status_code, 403)
        self.assertEqual(tech.post("/questions/ask", data={"question": "Can I ask?"}).status_code, 403)

    def test_full_loop_from_a_job_to_the_owner_and_back_to_julie(self):
        julie, owner = self.sign_in("office"), self.sign_in()
        claude_q = self.tool("ask_owner_question", question="Should I order the Bilstein kit today?")[0]
        r, qid = self.julie_asks(julie, "Can I tell Pat the Focus is ready Monday at 9?", back=f"/ro/{self.job}",
                                 about=f"Job #{self.job} · Pat Sample", waiting=True)
        self.assertTrue(r.headers["location"].startswith(f"/ro/{self.job}?sent_q="))
        job_page = julie.get(r.headers["location"]).text
        self.assertIn("Sent to Jae.", job_page)
        self.assertNotIn("marked as waiting on the customer", job_page)  # not the estimate-sent note

        page = owner.get("/questions").text  # customer-waiting first, ahead of Claude's older question
        self.assertLess(page.index("Focus is ready Monday"), page.index("Bilstein kit"))
        self.assertIn("From Julie", page)
        self.assertIn("From Claude", page)
        self.assertIn("Customer waiting", page)
        self.assertIn(f'href="/ro/{self.job}"', page)
        bell = owner.get("/notifications").text
        self.assertIn("From Julie · customer waiting · asked just now", bell)
        self.assertNotIn("ago ago", bell)
        self.assertNotIn("Asked just now ago", bell)
        with self.Session() as db:
            jae = db.get(User, 1)
        before = notifications.bell_count(jae)  # cached now; answering must drop the cache, not wait a minute

        self.assertEqual(owner.post(f"/questions/{qid}", data={"answer": "Yes, Monday 9"}).status_code, 303)
        self.assertEqual(notifications.bell_count(jae), before - 1)
        self.assertIn("Julie gets your answer", owner.get(f"/questions?saved={qid}").text)
        self.assertIn("Julie hasn’t read it yet", owner.get("/questions").text)

        mine = julie.get("/questions").text
        self.assertIn("Jae: Yes, Monday 9", mine)
        self.assertIn(f'action="/questions/{qid}/clear"', mine)
        self.assertIn("Jae answered: Yes, Monday 9", julie.get("/notifications").text)

        # Claude never picks up Julie's answer, and can't withdraw or clear her question
        listed = self.tool("list_owner_questions")[0]
        self.assertEqual([q["question_id"] for q in listed["answers_to_pick_up"]], [])
        self.assertEqual(self.tool("mark_answer_picked_up", question_id=qid)[0]["changed"], False)
        self.assertEqual([q["question_id"] for q in listed["waiting_on_owner"]], [claude_q["question"]["question_id"]])

        self.assertEqual(julie.post(f"/questions/{qid}/clear").status_code, 303)
        mine = julie.get("/questions").text
        self.assertNotIn("Jae: Yes, Monday 9", mine)
        self.assertIn("No new answers.", mine)
        self.assertIn("Julie read it", owner.get("/questions").text)
        self.assertNotIn("Jae answered", julie.get("/notifications").text)
        with self.Session() as db:
            self.assertEqual(db.get(ImperialTask, qid).status, owner_questions.PICKED_UP)

    def test_oldest_first_when_nobody_is_waiting(self):
        julie, owner = self.sign_in("office"), self.sign_in()
        self.tool("ask_owner_question", question="Should I order the Bilstein kit today?")
        self.julie_asks(julie, "Do we still have R134a on the shelf?")
        page = owner.get("/questions").text
        self.assertLess(page.index("Bilstein kit"), page.index("R134a"))

    def test_take_back_only_her_own_and_only_before_its_answered(self):
        julie, robin, owner = self.sign_in("office"), self.sign_in("office2"), self.sign_in()
        _, first = self.julie_asks(julie, "Can I give Pat a $20 discount?")
        _, again = self.julie_asks(julie, "Can I give Pat a $20 discount?")  # double tap: same question
        self.assertEqual(first, again)
        self.assertNotIn("$20 discount", robin.get("/questions").text)  # each login sees its own
        self.assertEqual(robin.post(f"/questions/{first}/take-back").status_code, 404)
        self.assertEqual(julie.post(f"/questions/{first}/take-back").status_code, 303)
        self.assertNotIn("$20 discount", owner.get("/questions").text)
        late = owner.post(f"/questions/{first}", data={"answer": "Yes"})
        self.assertEqual(late.status_code, 422)
        self.assertIn("Julie already took that question back", late.text)

        _, second = self.julie_asks(julie, "Can Pat pick up after 6?")
        owner.post(f"/questions/{second}", data={"answer": "No, by 6"})
        self.assertEqual(julie.post(f"/questions/{second}/take-back").status_code, 409)
        self.assertEqual(julie.post(f"/questions/{first}/clear").status_code, 409)  # never answered
        self.assertEqual(robin.post(f"/questions/{second}/clear").status_code, 404)

    def test_bad_input_and_off_site_back_are_refused(self):
        julie = self.sign_in("office")
        self.assertEqual(julie.post("/questions/ask", data={"question": "?"}).status_code, 422)
        r, qid = self.julie_asks(julie, "Where do the spare keys go?", back="https://evil.example/ro/1")
        self.assertTrue(r.headers["location"].startswith("/questions?sent_q="))
        r, qid = self.julie_asks(julie, "Is the lift free at 2?", back="//evil.example/x")
        self.assertTrue(r.headers["location"].startswith("/questions?sent_q="))
        with self.Session() as db:
            self.assertIsNone(owner_questions.info(db.get(ImperialTask, qid)).get("link"))
