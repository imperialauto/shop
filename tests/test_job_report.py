"""The repair report on every job's customer link and invoice (app/job_report.py): tech notes with a per-note switch,
test results with their reading and photo, before and after photos per repair, and what's next.

These check outcomes: the customer sees exactly the notes switched on and never the shop's own tech notes box, a
note with a price, cost, supplier or "ask him" is saved shop only, the bill's total doesn't move, a test's photo
sits with its test (once), a repair's before and after pair up under it with their captions, the PDF carries the
same report, a tech can't flip what the customer sees, and the assistant's tool saves the same way.
Made-up data, private database. Nothing texts or emails anyone."""
import base64
import json
import re
import unittest
from unittest.mock import patch

from sqlalchemy import text

from test_customer_links import JPG, PNG, TOKEN, _Job, money
from test_agent_api import ALL, PASSWORD

from app import customer_links, estimate_pdf, job_report
from app.dispatch_model import DispatchItem
from app.models import Communication, LineItem, RepairOrder, RoAttachment, User

SHOP_BLOB = "[Dec 07 09:15 AM Jae] Ask him about the gas cap\n[Dec 07 09:20 AM Jae] Bearing kit cost us $142 at AutoZone"


class _Report(_Job):
    def setUp(self):
        super().setUp()
        with self.Session() as db:
            db.get(LineItem, 1).description = "[Oil change] Oil change, synthetic"
            db.get(RepairOrder, 25).tech_notes = SHOP_BLOB
            from app.auth import hash_password
            db.add(User(id=9, username="crew", password_hash=hash_password(PASSWORD), role="tech"))
            db.commit()

    def add(self, client=None, **form):
        r = (client or self.owner).post("/ro/25/report", data=form)
        self.assertEqual(r.status_code, 303, r.text[:300])
        return r.headers["location"]

    def rows(self):
        with self.Session() as db:
            return [(r.kind, r.body, r.shown, r.hidden_reason) for r in job_report.items(db, 25)]

    def report_part(self, page):
        self.assertIn('id="report"', page)
        return page[page.index('id="report"'):page.index('id="findings"')]


class NotesShowOnlyWhenSwitchedOn(_Report):
    def test_a_new_note_shows_and_the_shop_box_never_does(self):
        where = self.add(kind="note", body="Replaced the drain plug washer", shown="on", shown_choice="1")
        self.assertIn("report=added", where)
        page = self.page()
        self.assertIn("Replaced the drain plug washer", self.report_part(page))
        self.assertNotIn("gas cap", page)                 # the shop-only tech notes box
        self.assertNotIn("$142", page)
        self.assertNotIn("AutoZone", page)

    def test_the_old_tech_notes_switch_can_no_longer_dump_the_box(self):
        with self.Session() as db:
            customer_links.save(db, 25, "owner")
            db.query(customer_links.CustomerLink).filter_by(repair_order_id=25).update(
                {"shows": json.dumps({"tech_notes": True, "bill": True})})
            db.commit()
        self.assertNotIn("gas cap", self.page())

    def test_a_note_that_reads_like_shop_talk_is_saved_shop_only(self):
        for body in ("Bearing kit cost us $142", "Got it from AutoZone", "Ask him about the gas cap",
                     "PO IAC-0025 on order", "Our cost was high, good margin"):
            self.assertIn("report=hidden", self.add(kind="note", body=body))
        self.assertTrue(all(not shown and why for _k, _b, shown, why in self.rows()))
        page = self.page()
        text = re.sub(r"<style.*?</style>|<script.*?</script>|<[^>]+>", " ", page, flags=re.S)  # what the customer reads
        for word in ("$142", "AutoZone", "gas cap", "IAC-0025", "margin"):
            self.assertNotIn(word, text)
        self.assertNotIn('id="report"', page)               # nothing switched on, so no report card at all

    def test_the_office_can_hide_one_and_switch_one_back_on(self):
        self.add(kind="note", body="Topped off coolant")
        self.add(kind="note", body="Ask him about the gas cap")
        with self.Session() as db:
            shown_id, hidden_id = [r.id for r in job_report.items(db, 25)]
        self.owner.post(f"/ro/25/report/{shown_id}/show", data={})              # hide
        self.owner.post(f"/ro/25/report/{hidden_id}/show", data={"shown": "on"})  # the office's own call
        page = self.page()
        self.assertNotIn("Topped off coolant", page)
        self.assertIn("Ask him about the gas cap", page)
        self.assertEqual([r[3] for r in self.rows()], [None, None])

    def test_the_bill_does_not_move(self):
        before = money(self.page(), "data-total")
        self.add(kind="note", body="Replaced the drain plug washer")
        self.add(kind="test", body="Battery load test", reading="12.4 V", result="pass")
        self.add(kind="next", body="Recheck the battery in six months")
        page = self.page()
        self.assertEqual(money(page, "data-total"), before)
        self.assertEqual(money(page, "data-balance"), 220.00)

    def test_the_report_switch_turns_the_whole_card_off(self):
        self.add(kind="note", body="Replaced the drain plug washer")
        self.owner.post("/ro/25/customer-link", data={"show_bill": "on"})  # every other box unticked
        self.assertNotIn("drain plug washer", self.page())

    def test_copy_a_shop_note_line_into_the_report_without_its_stamp(self):
        with self.Session() as db:
            db.get(RepairOrder, 25).tech_notes = "[Dec 07 09:15 AM Gio] Battery tested 12.1 V, weak\n" + SHOP_BLOB
            db.commit()
        r = self.owner.post("/ro/25/report/from-notes", data={"line": "0", "kind": "note"})
        self.assertIn("report=added", r.headers["location"])
        self.assertEqual(self.rows()[0][1], "Battery tested 12.1 V, weak")
        r = self.owner.post("/ro/25/report/from-notes", data={"line": "2", "kind": "note"})
        self.assertIn("report=hidden", r.headers["location"])  # the $142 line stays shop only
        part = self.report_part(self.page())
        self.assertIn("Battery tested 12.1 V, weak", part)
        self.assertNotIn("$142", part)


class TestsPhotosAndNext(_Report):
    def test_a_test_shows_its_reading_result_and_photo_once(self):
        att = self.photo(25, "tester.jpg", visibility="internal", data=JPG, kind="image/jpeg")
        with self.Session() as db:
            customer_links.set_photo_note(db, 25, att, "Tester reading", "", "owner")
            db.commit()
        self.add(kind="test", body="Battery load test", reading="12.4 V, 380 of 650 CCA", result="watch",
                 attachment_id=str(att))
        with self.Session() as db:
            self.assertEqual(db.get(RoAttachment, att).visibility, "customer")  # shows with the test
        page = self.page()
        part = self.report_part(page)
        for bit in ("Battery load test", "Keep an eye on it", "12.4 V, 380 of 650 CCA", f"/files/{att}",
                    "Tester reading"):
            self.assertIn(bit, part)
        self.assertEqual(page.count(f'src="/status/{TOKEN}/files/{att}"'), 1)  # not again under Photos
        self.assertEqual(self.public.get(f"/status/{TOKEN}/files/{att}").status_code, 200)

    def test_hiding_a_test_hides_its_photo(self):
        att = self.photo(25, "tester.jpg", data=JPG, kind="image/jpeg")
        self.add(kind="test", body="Charging system test", result="pass", attachment_id=str(att))
        with self.Session() as db:
            item = job_report.items(db, 25)[0].id
        self.owner.post(f"/ro/25/report/{item}/show", data={})
        self.assertNotIn(f"/files/{att}", self.page())
        self.assertEqual(self.public.get(f"/status/{TOKEN}/files/{att}").status_code, 404)

    def test_next_steps_show_under_whats_next(self):
        self.add(kind="next", body="Recheck the battery in six months")
        part = self.report_part(self.page())
        self.assertIn("What's next for your car", part)
        self.assertIn("Recheck the battery in six months", part)

    def test_another_jobs_photo_and_bad_input_are_refused(self):
        theirs = self.photo(26, "theirs.png")
        for form in ({"kind": "test", "body": "x", "attachment_id": str(theirs)},
                     {"kind": "note", "body": "   "},
                     {"kind": "gossip", "body": "x"},
                     {"kind": "note", "body": "x", "estimate_job": "Brake job"}):
            self.assertIn("report=failed", self.add(**form), form)
        self.assertEqual(self.rows(), [])


class BeforeAndAfter(_Report):
    def staged(self, name, stage, caption):
        att = self.photo(25, name, data=JPG, kind="image/jpeg")
        with self.Session() as db:
            db.get(RoAttachment, att).estimate_job = "Oil change"
            customer_links.set_photo_note(db, 25, att, caption, "", "owner", stage=stage)
            db.commit()
        return att

    def test_a_repair_pairs_its_before_and_after_with_captions(self):
        before = self.staged("old.jpg", "before", "Old filter, dark oil")
        after = self.staged("new.jpg", "after", "New filter, clean oil")
        page = self.page()
        part = self.report_part(page)
        self.assertIn("Before and after", part)
        self.assertIn("Oil change", part)
        self.assertLess(part.index(f"/files/{before}"), part.index(f"/files/{after}"))
        self.assertIn("Old filter, dark oil", part)
        self.assertIn("New filter, clean oil", part)
        self.assertEqual(page.count(f'src="/status/{TOKEN}/files/{before}"'), 1)
        self.assertEqual(page.count(f'src="/status/{TOKEN}/files/{after}"'), 1)

    def test_before_photos_stay_under_the_job_until_there_is_an_after(self):
        before = self.staged("old.jpg", "before", "Old filter")
        page = self.page()
        self.assertNotIn('id="report"', page)
        self.assertIn(f"/files/{before}", page)  # still under its job, as the reason for the work

    def test_upload_and_link_card_save_the_mark(self):
        r = self.owner.post("/ro/25/attachments", data={"estimate_job": "Oil change", "visibility": "customer",
                                                         "caption": "After", "stage": "after"},
                            files={"files": ("after.jpg", JPG, "image/jpeg")})
        self.assertIn(r.status_code, (200, 303))
        with self.Session() as db:
            att = db.query(RoAttachment).filter_by(filename="after.jpg").one().id
            self.assertEqual(customer_links.settings(db, 25)["photo_notes"][str(att)]["stage"], "after")
        self.owner.post("/ro/25/customer-link", data={"show_bill": "on", "show_photos": "on", "show_report": "on",
                                                       f"caption_{att}": "After", f"stage_{att}": "before"})
        with self.Session() as db:
            self.assertEqual(customer_links.settings(db, 25)["photo_notes"][str(att)]["stage"], "before")
        # A caption edit from a form without the pick keeps the mark.
        self.owner.post("/ro/25/customer-link", data={"show_bill": "on", f"caption_{att}": "New caption"})
        with self.Session() as db:
            self.assertEqual(customer_links.settings(db, 25)["photo_notes"][str(att)],
                             {"caption": "New caption", "area": "", "stage": "before"})


class InvoicePdf(_Report):
    def test_pdf_carries_the_shown_report_only(self):
        self.add(kind="note", body="Replaced the drain plug washer")
        self.add(kind="note", body="Ask him about the gas cap")       # shop only
        self.add(kind="test", body="Battery load test", reading="12.4 V", result="pass")
        self.add(kind="next", body="Recheck the battery in six months")
        seen = {}
        real = estimate_pdf.build

        def spy(*args, **kwargs):
            seen.update(kwargs)
            return real(*args, **kwargs)
        from reportlab import rl_config
        with patch.object(estimate_pdf, "build", spy), patch.object(rl_config, "pageCompression", 0):
            pdf = self.public.get(f"/status/{TOKEN}/bill.pdf")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(seen["report"], {"notes": ["Replaced the drain plug washer"],
                                          "tests": [("Battery load test", "12.4 V", "Passed")],
                                          "next": ["Recheck the battery in six months"]})
        self.assertIn(b"REPAIR REPORT", pdf.content)
        self.assertIn(b"Recheck the battery in six months", pdf.content)
        self.assertNotIn(b"gas cap", pdf.content)


class WhoCanDoWhat(_Report):
    def test_a_tech_can_add_but_not_switch_or_share_a_photo(self):
        tech = self.sign_in("crew")
        att = self.photo(25, "tester.jpg", visibility="internal", data=JPG, kind="image/jpeg")
        self.add(tech, kind="test", body="Battery load test", result="pass", attachment_id=str(att),
                 shown_choice="1")  # a tech can't save one hidden or shared by form tricks
        with self.Session() as db:
            item = job_report.items(db, 25)[0]
            self.assertTrue(item.shown)
            self.assertEqual(db.get(RoAttachment, att).visibility, "internal")  # the office shares photos
        self.assertEqual(tech.post(f"/ro/25/report/{item.id}/show", data={}).status_code, 403)
        self.assertEqual(tech.post("/ro/25/report/from-notes", data={"line": "0"}).status_code, 403)
        self.assertNotIn(f"/files/{att}", self.page())
        self.assertIn("Battery load test", self.page())
        self.assertEqual(tech.post(f"/ro/25/report/{item.id}/delete").status_code, 303)  # their own
        self.assertEqual(self.rows(), [])

    def test_job_page_card_shows_both_kinds_and_says_shop_only(self):
        self.add(kind="note", body="Ask him about the gas cap")
        job = self.owner.get("/ro/25").text
        self.assertIn('id="job-report"', job)
        self.assertIn("Shop only: it reads like a reminder for the shop", job)
        self.assertIn("Show the customer", job)
        self.assertIn("shop only", job)  # the tech notes box is labeled

    def test_works_before_the_database_update(self):
        with self.engine.begin() as conn:
            conn.execute(text("DROP TABLE job_report_items"))
        job_report._ready.clear()
        try:
            page = self.page()
            self.assertEqual(money(page, "data-total"), 220.00)
            self.assertNotIn("gas cap", page)
            self.assertIn("turns on after its database update", self.owner.get("/ro/25").text)
            self.assertIn("report=failed", self.add(kind="note", body="x"))
        finally:
            job_report._ready.clear()

    def test_nothing_is_texted(self):
        self.add(kind="note", body="Replaced the drain plug washer")
        self.add(kind="next", body="Recheck the battery in six months")
        self.page()
        with self.Session() as db:
            self.assertEqual(db.query(DispatchItem).count(), 0)
            self.assertEqual(db.query(Communication).count(), 0)


class AssistantTool(_Report):
    def rpc(self, headers, name, arguments):
        r = self.client.post("/internal/agent/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
        return r.json()["result"]

    def test_add_report_item_saves_shows_and_guards(self):
        _, headers = self.issue(ALL)
        out = self.rpc(headers, "add_job_photo", {"job_id": 25, "image_base64": base64.b64encode(JPG).decode(),
                                                  "caption": "Tester", "show_customer": True})
        photo = json.loads(out["content"][0]["text"])["photo_id"]
        out = self.rpc(headers, "add_report_item", {"job_id": 25, "kind": "test", "text": "Battery load test",
                                                    "reading": "12.4 V", "result": "pass", "photo_id": photo})
        self.assertFalse(out["isError"], out)
        self.assertTrue(json.loads(out["content"][0]["text"])["shown_to_customer"])
        out = self.rpc(headers, "add_report_item", {"job_id": 25, "kind": "note", "text": "Bearing cost us $142"})
        data = json.loads(out["content"][0]["text"])
        self.assertFalse(data["shown_to_customer"])
        self.assertEqual(data["hidden_because"], "it has a price in it")
        part = self.report_part(self.page())
        self.assertIn("Battery load test", part)
        self.assertIn(f"/files/{photo}", part)
        self.assertNotIn("$142", self.page())
        link = json.loads(self.rpc(headers, "get_customer_link", {"job_id": 25})["content"][0]["text"])
        self.assertEqual((link["report_items_shown"], link["report_items_shop_only"]), (1, 1))

    def test_add_job_photo_can_mark_before_and_after(self):
        _, headers = self.issue(ALL)
        ids = []
        for stage in ("before", "after"):
            out = self.rpc(headers, "add_job_photo", {"job_id": 25, "image_base64": base64.b64encode(JPG).decode(),
                                                      "job": "Oil change", "stage": stage, "show_customer": True,
                                                      "caption": stage.title() + " shot"})
            self.assertFalse(out["isError"], out)
            ids.append(json.loads(out["content"][0]["text"])["photo_id"])
        part = self.report_part(self.page())
        self.assertIn("Before shot", part)
        self.assertIn("After shot", part)
        self.assertLess(part.index(f"/files/{ids[0]}"), part.index(f"/files/{ids[1]}"))


class ShopSideGuard(unittest.TestCase):
    def test_repair_facts_pass_and_shop_talk_does_not(self):
        for fact in ("Replaced both front wheel bearings", "Battery tested 12.4 V", "Recheck in 6 months",
                     "Torqued lug nuts to 140 ft-lb", "Customer said it pulls left"):
            self.assertEqual(job_report.shop_side(fact), "", fact)
        for talk in ("$42.10 part", "cost us 30", "Napa had it", "todo: order the hub", "note: call back",
                     "tell the customer it's done", "invoice #4421 from the supplier"):
            self.assertTrue(job_report.shop_side(talk), talk)

    def test_strip_stamp(self):
        self.assertEqual(job_report.strip_stamp("[Dec 07 09:15 AM Gio] Battery 12.1 V"), "Battery 12.1 V")
        self.assertEqual(job_report.strip_stamp("Dec 7 9:15 AM (Claude): Rotors at spec"), "Rotors at spec")
        self.assertEqual(job_report.strip_stamp("Plain line"), "Plain line")


if __name__ == "__main__":
    unittest.main()
