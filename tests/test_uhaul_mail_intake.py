"""U-Haul emails in the dashboard's own inbox land on the U-Haul page by themselves. Made-up data and a pretend
mailbox only; nothing is sent, texted or done at U-Haul."""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from sqlalchemy.exc import OperationalError

import mail_fake
from test_mail_inbox import SHOP, _Setup

from app import uhaul
from app.dispatch_model import DispatchItem
from app.mail_model import MailMessage, MailThread
from app.uhaul import UhaulRequest

FIX = Path(__file__).parent / "fixtures" / "uhaul"
ROADSIDE = "U-Haul Customer Pat Example needs roadside assistance!"
OFFER = "https://roadside.uhaul.net/r/made-up-token"
SENDER = "U-Haul Roadside <noreply@roadside.uhaul.com>"
RDM = "Repair Dispatch <721_rdm@uhaul.com>"


class _Intake(_Setup):
    def setUp(self):
        super().setUp()
        self.uenv = patch.dict(os.environ, {"UHAUL_ENABLED": "true", "MAIL_SYNC_ENABLED": "true"})
        self.uenv.start()
        os.environ.pop("UHAUL_INTAKE_KEY", None)
        uhaul._ready.clear()

    def tearDown(self):
        self.uenv.stop()
        uhaul._ready.clear()
        super().tearDown()

    def now(self, minutes=0):
        return datetime.now(timezone.utc) - timedelta(minutes=minutes)

    def requests(self):
        with self.Session() as db:
            return db.query(UhaulRequest).order_by(UhaulRequest.id).all()


class LiveMailTests(_Intake):
    def setUp(self):
        super().setUp()
        self.sync()  # first connect: an empty mailbox, so later mail arrives as live mail

    def test_roadside_offer_lands_once_with_its_link_and_the_alert_points_there(self):
        self.fake.add(mail_fake.raw_message("r1", "tr1", SENDER, ROADSIDE, f"Can you help? {OFFER}", when=self.now(2)))
        self.fake.add(mail_fake.raw_message("r2", "tr1", SENDER, ROADSIDE, f"Still open. {OFFER}", when=self.now(1)))
        self.sync()
        [req] = self.requests()
        self.assertEqual((req.kind, req.status, req.customer_name, req.offer_url, req.resend_count),
                         ("roadside", "new", "Pat Example", OFFER, 1))
        self.assertEqual(req.message_id, "<r1@mail.example.test>")
        with self.Session() as db:
            [item] = db.query(DispatchItem).all()
            self.assertIn(f"U-Haul page (request #{req.id})", item.proposed_action)
            self.assertEqual(item.urgency, "urgent")
        page = self.sign_in("owner").get("/uhaul")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Pat Example", page.text)
        self.assertIn(OFFER, page.text)
        self.assertNotIn("aren't coming in on their own", page.text)
        self.assertEqual(self.fake.sent, [])

    def test_repair_po_reads_its_details(self):
        body = (FIX / "rpo_dispatch.txt").read_text()
        self.fake.add(mail_fake.raw_message("p1", "tp1", RDM, "U-Haul Repair 5108 DC 9999X RPO: 478-00888BA", body,
                                            when=self.now(1)))
        self.sync()
        [req] = self.requests()
        self.assertEqual((req.kind, req.rpo_number, req.estimated_amount, req.vin, req.status),
                         ("rpo", "478-00888BA", 150.0, "1FDXE4FS5JDC99999", "new"))
        self.assertTrue(req.reason.startswith("AC blowing hot air"))

    def test_html_only_offer_keeps_its_link(self):
        html = f'<p>Can you help? <a href="{OFFER}">Click here for details</a></p>'
        self.fake.add(mail_fake.raw_message("h1", "th1", SENDER, ROADSIDE, "", html=html, when=self.now(1)))
        self.sync()
        [req] = self.requests()
        self.assertEqual(req.offer_url, OFFER)

    def test_look_alikes_other_uhaul_mail_and_my_own_mail_open_nothing(self):
        self.fake.add(mail_fake.raw_message("x1", "tx1", "U-Haul <noreply@uhaul.com.evil.example>", ROADSIDE,
                                            f"Can you help? {OFFER}", when=self.now(3)))
        self.fake.add(mail_fake.raw_message("x2", "tx2", "Vendor Portal <vendors@uhaul.com>", "Please upload COI",
                                            "Your certificate has expired.", when=self.now(2)))
        self.fake.add(mail_fake.raw_message("x3", "tx3", f"Shop <{SHOP}>", ROADSIDE,
                                            "forwarded", labels=("SENT",), when=self.now(1)))
        self.sync()
        self.assertEqual(self.requests(), [])
        with self.Session() as db:
            self.assertEqual(db.query(MailMessage).count(), 3)  # the mail itself is still saved

    def test_off_until_uhaul_is_switched_on(self):
        with patch.dict(os.environ, {"UHAUL_ENABLED": ""}):
            uhaul._ready.clear()
            self.fake.add(mail_fake.raw_message("o1", "to1", SENDER, ROADSIDE, OFFER, when=self.now(1)))
            self.sync()
        self.assertEqual(self.requests(), [])
        with self.Session() as db:
            self.assertEqual(db.query(MailMessage).count(), 1)
            [item] = db.query(DispatchItem).all()
            self.assertIn("Open it in Email", item.proposed_action)

    def test_a_filing_failure_never_stops_the_mail_check(self):
        with patch.object(uhaul, "receive", side_effect=OperationalError("x", {}, Exception("db hiccup"))):
            self.fake.add(mail_fake.raw_message("f1", "tf1", SENDER, ROADSIDE, OFFER, when=self.now(1)))
            result = self.sync()
        self.assertEqual(result["new"], 1)
        self.assertEqual(self.requests(), [])
        with self.Session() as db:
            self.assertEqual(db.query(MailMessage).count(), 1)
            self.assertEqual(db.query(DispatchItem).count(), 1)
        # the next email files normally
        self.fake.add(mail_fake.raw_message("f2", "tf2", SENDER, ROADSIDE.replace("Pat", "Sam"), OFFER, when=self.now()))
        self.sync()
        self.assertEqual([r.customer_name for r in self.requests()], ["Sam Example"])

    def test_owner_sees_the_email_link_office_does_not(self):
        self.fake.add(mail_fake.raw_message("l1", "tl1", SENDER, ROADSIDE, OFFER, when=self.now(1)))
        self.sync()
        [req] = self.requests()
        with self.Session() as db:
            thread = db.query(MailThread).filter_by(gmail_thread_id="tl1").one()
        owner = self.sign_in("owner").get(f"/uhaul/{req.id}")
        self.assertIn(f'href="/mail/t/{thread.id}"', owner.text)
        office = self.sign_in("office").get(f"/uhaul/{req.id}")
        self.assertEqual(office.status_code, 200)
        self.assertNotIn("Open the email", office.text)


class HistoryImportTests(_Intake):
    def seed_history(self):
        """Mail that came in before this was switched on: stored by the first connect, never filed."""
        body = (FIX / "rpo_dispatch.txt").read_text()
        self.fake.add(mail_fake.raw_message("a1", "ta1", RDM, "U-Haul Repair RPO: 478-00888BA", body,
                                            when=self.now(60 * 24 * 3)), record=False)
        self.fake.add(mail_fake.raw_message("a2", "ta2", SENDER, ROADSIDE, OFFER, when=self.now(60 * 24 * 2)), record=False)
        self.fake.add(mail_fake.raw_message("a3", "ta3", RDM, "U-Haul Repair RPO: 478-00111AA",
                                            body.replace("478-00888BA", "478-00111AA"),
                                            when=self.now(60 * 24 * 45)), record=False)  # older than 30 days
        self.fake.add(mail_fake.raw_message("a4", "ta4", "Vendor Portal <vendors@uhaul.com>", "Please upload COI",
                                            "Your certificate has expired.", when=self.now(60)), record=False)
        result = self.sync()
        self.assertEqual(result["mode"], "backfill")

    def test_first_connect_files_nothing_then_the_button_brings_in_30_days_once(self):
        self.seed_history()
        self.assertEqual(self.requests(), [])
        owner = self.sign_in("owner")
        page = owner.get("/uhaul")
        self.assertIn("Bring in U-Haul emails", page.text)
        r = owner.post("/uhaul/import-mail")
        self.assertEqual(r.status_code, 303)
        shown = owner.get(r.headers["location"])
        self.assertIn("Checked 3 U-Haul emails from the last 30 days: 2 new requests added.", shown.text)
        reqs = self.requests()
        self.assertEqual(sorted((x.kind, x.rpo_number or x.customer_name) for x in reqs),
                         [("roadside", "Pat Example"), ("rpo", "478-00888BA")])
        # a roadside offer from two days ago reads as missed, not as a live offer
        roadside = next(x for x in reqs if x.kind == "roadside")
        self.assertEqual(uhaul.shown_status(roadside), "missed")
        again = owner.post("/uhaul/import-mail")
        self.assertIn("0 new requests added, 2 already here.", owner.get(again.headers["location"]).text)
        self.assertEqual(len(self.requests()), 2)
        self.assertEqual(self.fake.sent, [])

    def test_import_is_for_the_office_and_off_until_switched_on(self):
        self.seed_history()
        self.assertEqual(self.sign_in("office").post("/uhaul/import-mail").status_code, 303)
        self.assertEqual(len(self.requests()), 2)
        with patch.dict(os.environ, {"UHAUL_ENABLED": ""}):
            uhaul._ready.clear()
            self.assertEqual(self.sign_in("owner").post("/uhaul/import-mail").status_code, 503)
        uhaul._ready.clear()

    def test_button_needs_the_inbox_and_the_note_says_when_mail_is_not_checked_by_itself(self):
        owner = self.sign_in("owner")
        with patch.dict(os.environ, {"MAIL_SYNC_ENABLED": ""}):
            page = owner.get("/uhaul")
        self.assertIn("Bring in U-Haul emails", page.text)
        self.assertIn("aren't coming in on their own", page.text)
        with patch.dict(os.environ, {"MAIL_INBOX_ENABLED": ""}):
            page = owner.get("/uhaul")
        self.assertNotIn("Bring in U-Haul emails", page.text)


class PreviewMailSeedTests(_Intake):
    def test_preview_mailbox_lands_one_live_offer_and_leaves_history_for_the_button(self):
        from app import preview_seed
        from app.mail_model import MailAccount
        with self.Session() as db:
            db.query(MailAccount).delete()
            db.commit()
        with patch.object(preview_seed, "SessionLocal", self.Session):
            with patch.object(preview_seed, "preview_mode", return_value=False):
                self.assertEqual(preview_seed.seed_uhaul_mail(), 0)
            with patch.object(preview_seed, "preview_mode", return_value=True):
                self.assertEqual(preview_seed.seed_uhaul_mail(), 5)
                self.assertEqual(preview_seed.seed_uhaul_mail(), 0)
        self.assertEqual(sorted(r.customer_name for r in self.requests()), ["Jordan Sample", "Riley Placeholder"])
        owner = self.sign_in("owner")
        r = owner.post("/uhaul/import-mail")
        self.assertIn("Checked 5 U-Haul emails from the last 30 days: 2 new requests added, 2 already here.",
                      owner.get(r.headers["location"]).text)
        self.assertEqual(sorted(x.rpo_number or x.customer_name for x in self.requests()),
                         ["478-00555CC", "Casey Example", "Jordan Sample", "Riley Placeholder"])
        self.assertEqual(self.fake.sent, [])
