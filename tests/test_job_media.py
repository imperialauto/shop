"""Photos and videos on each estimate job, with why it's needed (Dec 6, Jae: "there's still not a place for me to
upload the photos and videos, so they are put on that link so she can see what she's approving for").

Outcomes, not clicks: a video uploads to the job it shows, sits inside that job on the customer's link and on the
approval page with the shop's why note, plays a piece at a time the way an iPhone asks for it, shop-only files and
other jobs' files never show, and nothing is texted. Made-up data, private database."""
import base64
import json
import pathlib
from unittest.mock import patch

from test_agent_api import ALL, PASSWORD, _Setup

from app import customer_links
from app.auth import hash_password
from app.models import Communication, Customer, LineItem, RepairOrder, RoAttachment, User, Vehicle
from app.routes import ro_evidence

TOKEN = "escalade-like-token-" + "z" * 30
OTHER = "someone-else-token-" + "q" * 30
ROOT = pathlib.Path(__file__).resolve().parent.parent
MP4 = (ROOT / "app" / "preview_data" / "sample-clip.mp4").read_bytes()
WEBM = (ROOT / "tests" / "fixtures" / "sample-clip.webm").read_bytes()
MOV = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00" + b"\x00" * 200  # how an iPhone .MOV starts
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
STRUTS, BEARINGS = "Front air struts", "Front wheel bearings"


class _Estimate(_Setup):
    """Shaped like Michaela's Escalade (job 14): two jobs waiting on the customer, each approved or declined whole."""

    def setUp(self):
        super().setUp()
        with self.Session() as db:
            db.add(User(id=3, username="crew", password_hash=hash_password(PASSWORD), role="tech"))
            db.add(Customer(id=1, first_name="Robin", last_name="Sample", phone="(602) 555-0188"))
            db.add(Vehicle(id=1, customer_id=1, year=2012, make="Cadillac", model="Escalade"))
            db.add(RepairOrder(id=30, customer_id=1, vehicle_id=1, status="waiting_approval", public_token=TOKEN))
            db.add(Customer(id=2, first_name="Sam", last_name="Other", phone="(602) 555-0101"))
            db.add(Vehicle(id=2, customer_id=2, year=2010, make="Ford", model="F-150"))
            db.add(RepairOrder(id=31, customer_id=2, vehicle_id=2, status="waiting_approval", public_token=OTHER))
            db.add_all([
                LineItem(id=1, repair_order_id=30, description=f"[{STRUTS}] Shock kit", item_type="part",
                         quantity=1, unit_price=400, approval="pending"),
                LineItem(id=2, repair_order_id=30, description=f"[{STRUTS}] Labor", item_type="labor",
                         quantity=2, unit_price=150, approval="pending"),
                LineItem(id=3, repair_order_id=30, description=f"[{BEARINGS}] Hub bearings", item_type="part",
                         quantity=1, unit_price=180, approval="pending"),
                LineItem(id=4, repair_order_id=30, description=f"[{BEARINGS}] Labor", item_type="labor",
                         quantity=1.5, unit_price=150, approval="pending"),
                LineItem(id=5, repair_order_id=31, description="[Brakes] Pads", item_type="part",
                         quantity=1, unit_price=90, approval="pending"),
            ])
            db.commit()
        self.owner = self.sign_in("owner")
        self.tech = self.sign_in("crew")
        from fastapi.testclient import TestClient
        from app.main import app
        self.public = TestClient(app, follow_redirects=False)

    def upload(self, client, data, name="clip.mp4", ro_id=30, **form):
        r = client.post(f"/ro/{ro_id}/attachments", headers={"Accept": "application/json"},
                        files=[("files", (name, data, "application/octet-stream"))], data=form)
        return r

    def saved_id(self, r):
        self.assertEqual(r.status_code, 200, r.text[:300])
        return r.json()["saved"][0]["id"]

    def link(self):
        r = self.public.get(f"/status/{TOKEN}")
        self.assertEqual(r.status_code, 200, r.text[:300])
        return r.text

    def approval(self):
        r = self.public.get(f"/sign/ro/{TOKEN}")
        self.assertEqual(r.status_code, 200, r.text[:300])
        return r.text


class Sniffing(_Estimate):
    def test_phone_videos_are_known_by_their_bytes(self):
        self.assertEqual(ro_evidence.sniff(MP4[:16]), "video/mp4")
        self.assertEqual(ro_evidence.sniff(WEBM[:16]), "video/webm")
        self.assertEqual(ro_evidence.sniff(MOV[:16]), "video/quicktime")
        self.assertEqual(ro_evidence.sniff(PNG[:16]), "image/png")
        self.assertIsNone(ro_evidence.sniff(b"just some text here"))


class UploadToAJob(_Estimate):
    def test_a_video_goes_on_the_job_it_shows_and_the_customer_sees_it(self):
        r = self.upload(self.owner, MP4, estimate_job="front AIR struts", visibility="customer", caption="Strut leaking")
        att_id = self.saved_id(r)
        self.assertEqual(r.json()["saved"][0]["estimate_job"], STRUTS)  # the estimate's own spelling
        with self.Session() as db:
            att = db.get(RoAttachment, att_id)
            self.assertEqual((att.content_type, att.visibility, att.size), ("video/mp4", "customer", len(MP4)))
            self.assertIsNone(att.line_item_id)
            self.assertIsNone(att.inspection_area)
        self.assertEqual(customer_links.settings(self.Session(), 30)["photo_notes"][str(att_id)]["caption"],
                         "Strut leaking")

    def test_a_job_not_on_this_estimate_is_refused(self):
        self.assertEqual(self.upload(self.owner, MP4, estimate_job="Brakes").status_code, 422)  # job 31's job
        self.assertEqual(self.upload(self.owner, PNG, line_item_id="job:Nope").status_code, 422)
        with self.Session() as db:
            self.assertEqual(db.query(RoAttachment).count(), 0)

    def test_the_picker_value_job_name_works_too(self):
        att_id = self.saved_id(self.upload(self.owner, PNG, name="p.png", line_item_id=f"job:{BEARINGS}"))
        with self.Session() as db:
            self.assertEqual(db.get(RoAttachment, att_id).estimate_job, BEARINGS)

    def test_techs_uploads_start_shop_only(self):
        att_id = self.saved_id(self.upload(self.tech, MP4, estimate_job=STRUTS, visibility="customer"))
        with self.Session() as db:
            self.assertEqual(db.get(RoAttachment, att_id).visibility, "internal")
        self.assertNotIn(f"/files/{att_id}", self.link())

    def test_a_video_over_the_limit_is_refused_with_a_reason(self):
        with patch.object(ro_evidence, "MAX_VIDEO_BYTES", 1000):
            r = self.upload(self.owner, MP4, estimate_job=STRUTS)
        self.assertEqual(r.status_code, 422)
        self.assertIn("trim the video", r.json()["rejected"][0])

    def test_a_photo_still_has_the_10_mb_cap_but_a_bigger_video_fits(self):
        big_video = MP4 + b"\x00" * (11 * 1024 * 1024)
        self.saved_id(self.upload(self.owner, big_video, estimate_job=STRUTS))
        big_photo = PNG + b"\x00" * (11 * 1024 * 1024)
        self.assertEqual(self.upload(self.owner, big_photo, name="big.png", estimate_job=STRUTS).status_code, 422)

    def test_a_photo_can_be_moved_onto_a_job_and_off_again(self):
        att_id = self.saved_id(self.upload(self.owner, PNG, name="p.png"))
        r = self.owner.post(f"/ro/30/attachments/{att_id}/place", data={"place": f"job:{BEARINGS}"})
        self.assertEqual(r.status_code, 303)
        with self.Session() as db:
            self.assertEqual(db.get(RoAttachment, att_id).estimate_job, BEARINGS)
        self.owner.post(f"/ro/30/attachments/{att_id}/place", data={"place": "line:1"})
        with self.Session() as db:
            att = db.get(RoAttachment, att_id)
            self.assertEqual((att.line_item_id, att.estimate_job), (1, None))  # one place at a time


class WhyNotes(_Estimate):
    def test_office_saves_why_and_blank_clears_it(self):
        r = self.owner.post("/ro/30/job-notes", headers={"Accept": "application/json"},
                            data={"job": "front air struts", "why": "Both struts leak.\n\n  Truck sits low.  "})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"job": STRUTS, "why": "Both struts leak.\nTruck sits low."})
        self.assertEqual(customer_links.settings(self.Session(), 30)["job_notes"], {"front air struts": "Both struts leak.\nTruck sits low."})
        self.owner.post("/ro/30/job-notes", data={"job": STRUTS, "why": "  "})
        self.assertEqual(customer_links.settings(self.Session(), 30)["job_notes"], {})

    def test_the_why_note_is_sent_once(self):
        # The card's own script posts the note and shows "Saved". The in-place page loader must leave the form alone,
        # or the note goes out twice at once and the page reloads over the "Saved" line.
        import re
        page = self.owner.get("/ro/30").text
        form = re.search(r'<form[^>]*action="/ro/30/job-notes"[^>]*>', page)
        self.assertIsNotNone(form)
        self.assertIn("data-no-app", form.group(0))

    def test_only_the_office_writes_it_and_only_for_a_job_on_the_estimate(self):
        self.assertEqual(self.tech.post("/ro/30/job-notes", data={"job": STRUTS, "why": "x"}).status_code, 403)
        self.assertEqual(self.owner.post("/ro/30/job-notes", data={"job": "Brakes", "why": "x"}).status_code, 422)
        self.assertEqual(self.public.post("/ro/30/job-notes", data={"job": STRUTS, "why": "x"}).status_code, 302)


class WhatTheCustomerSees(_Estimate):
    def setUp(self):
        super().setUp()
        self.video = self.saved_id(self.upload(self.owner, MP4, estimate_job=STRUTS, visibility="customer",
                                               caption="Truck sitting low"))
        self.photo = self.saved_id(self.upload(self.owner, PNG, name="b.png", estimate_job=BEARINGS, visibility="customer"))
        self.private = self.saved_id(self.upload(self.owner, PNG, name="shop.png", estimate_job=BEARINGS))
        self.theirs = self.saved_id(self.upload(self.owner, PNG, name="o.png", ro_id=31, estimate_job="Brakes",
                                                visibility="customer"))
        self.owner.post("/ro/30/job-notes", data={"job": STRUTS, "why": "Both front air struts leak."})

    def test_the_link_shows_each_job_its_own_media_and_why(self):
        page = self.link()
        struts = page[page.index(f'data-job-why="{STRUTS}"'):page.index(f'data-job="{BEARINGS}"')]
        self.assertIn("Both front air struts leak.", struts)
        self.assertIn(f'/files/{self.video}#t=0.1', struts)
        self.assertIn("playsinline", struts)
        self.assertIn("Truck sitting low", struts)
        self.assertNotIn(f"/files/{self.photo}", struts)
        bearings = page[page.index(f'data-job-why="{BEARINGS}"'):]
        self.assertIn(f"/files/{self.photo}", bearings)
        for hidden in (self.private, self.theirs):
            self.assertNotIn(f"/files/{hidden}", page)
            self.assertEqual(self.public.get(f"/status/{TOKEN}/files/{hidden}").status_code, 404)
        self.assertNotIn('id="photos"', page)  # nothing loose: every file sits under its job

    def test_the_approval_page_puts_them_inside_the_job_they_approve(self):
        page = self.approval()
        struts = page[page.index(f'data-job="{STRUTS}"'):page.index(f'data-job="{BEARINGS}"')]
        self.assertIn("Both front air struts leak.", struts)
        self.assertIn(f"/files/{self.video}#t=0.1", struts)
        self.assertIn("playsinline", struts)
        self.assertIn("Approve job", struts)
        bearings = page[page.index(f'data-job="{BEARINGS}"'):]
        self.assertIn(f"/files/{self.photo}", bearings)
        self.assertNotIn('id="inspection-photos"', page)
        self.assertNotIn(f"/files/{self.private}", page)

    def test_with_the_bill_hidden_the_media_still_shows(self):
        self.owner.post("/ro/30/customer-link", data={"show_photos": "on"})
        page = self.link()
        self.assertIn(f"/files/{self.video}", page[page.index('id="photos"'):])

    def test_videos_play_a_piece_at_a_time(self):
        url = f"/status/{TOKEN}/files/{self.video}"
        r = self.public.get(url, headers={"Range": "bytes=0-99"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.headers["content-range"], f"bytes 0-99/{len(MP4)}")
        self.assertEqual(r.content, MP4[:100])
        self.assertEqual(r.headers["accept-ranges"], "bytes")
        self.assertEqual(r.headers["content-type"], "video/mp4")
        tail = self.public.get(url, headers={"Range": "bytes=-50"})
        self.assertEqual((tail.status_code, tail.content), (206, MP4[-50:]))
        self.assertEqual(self.public.get(url, headers={"Range": f"bytes={len(MP4)}-"}).status_code, 416)
        whole = self.public.get(url)
        self.assertEqual((whole.status_code, whole.content), (200, MP4))

    def test_an_iphone_mov_is_sent_as_mp4(self):
        mov = self.saved_id(self.upload(self.owner, MOV, name="IMG_1.MOV", estimate_job=STRUTS, visibility="customer"))
        r = self.public.get(f"/status/{TOKEN}/files/{mov}", headers={"Range": "bytes=0-"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.headers["content-type"], "video/mp4")
        self.assertEqual(r.content, MOV)

    def test_the_job_page_has_a_spot_on_each_job(self):
        page = self.owner.get("/ro/30").text
        card = page[page.index('id="job-media"'):page.index('id="inspection"')]
        for job in (STRUTS, BEARINGS):
            self.assertIn(f'data-job-upload="{job}"', card)
            self.assertIn(f'data-job-why="{job}"', card)
        self.assertIn('accept="image/*,video/*"', card)
        self.assertIn(f"/ro/30/attachments/{self.video}#t=0.1", card)
        self.assertIn("Both front air struts leak.", card)
        tech_page = self.tech.get("/ro/30").text
        self.assertNotIn('data-job-why="', tech_page)  # the office writes what the customer reads

    def test_a_photo_on_a_single_item_shows_its_caption_on_the_approval_page(self):
        # Dec 6: Jae's control arm photos sit on a labor line, not a job, and showed with no caption.
        with self.Session() as db:
            db.add(LineItem(id=6, repair_order_id=30, description="Labor: replace front lower control arms",
                            item_type="labor", quantity=2.6, unit_price=150, approval="pending"))
            db.commit()
        att = self.saved_id(self.upload(self.owner, PNG, name="arm.png", line_item_id="6", visibility="customer"))
        self.owner.post("/ro/30/customer-link", data={f"caption_{att}": "Cracked bushing at the frame",
                                                     "show_bill": "on", "show_photos": "on"})
        page = self.approval()
        item = page[page.index("Labor: replace front lower control arms"):]
        self.assertIn(f"/files/{att}", item)
        self.assertIn("<figcaption>Cracked bushing at the frame</figcaption>", item)
        self.assertIn('alt="Cracked bushing at the frame"', item)

    def test_the_job_count_updates_after_an_upload_without_a_reload(self):
        page = self.owner.get("/ro/30").text
        card = page[page.index('id="job-media"'):page.index('id="inspection"')]
        self.assertIn('li data-shared="1"', card)  # the video already shared on the struts job
        self.assertIn("var SHOW_SHARED = true;", card)
        self.assertIn("find('data-job-count', name)", card)
        self.assertIn("var SHOW_SHARED = false;", self.tech.get("/ro/30").text)

    def test_nothing_is_texted(self):
        self.link()
        self.approval()
        with self.Session() as db:
            self.assertEqual(db.query(Communication).count(), 0)


class AssistantTool(_Estimate):
    def rpc(self, headers, name, arguments):
        r = self.client.post("/internal/agent/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
        return r.json()["result"]

    def test_add_job_photo_can_put_a_video_on_a_job(self):
        _, headers = self.issue(ALL)
        out = self.rpc(headers, "add_job_photo", {"job_id": 30, "image_base64": base64.b64encode(MP4).decode(),
                                                  "job": "front air struts", "show_customer": True})
        self.assertFalse(out["isError"], out)
        data = json.loads(out["content"][0]["text"])
        self.assertEqual(data["job"], STRUTS)
        page = self.link()
        self.assertIn(f"/files/{data['photo_id']}", page[page.index(f'data-job-why="{STRUTS}"'):])
        bad = self.rpc(headers, "add_job_photo", {"job_id": 30, "image_base64": base64.b64encode(PNG).decode(),
                                                  "job": "Brakes"})
        self.assertTrue(bad["isError"])
