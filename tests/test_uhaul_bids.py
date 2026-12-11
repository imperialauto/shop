"""U-Haul bids (Dec 6): a roadside offer from email has to be bid on with an ETA in U-Haul's portal before U-Haul
awards it, and a lost bid goes to another vendor. Checks the outcomes, not just the clicks: no job or bill until
it's awarded, a lost request never becomes a job or a bill, the email alert closes when it's answered, and old
U-Haul alerts are marked closed (never deleted). Made-up data only; nothing is sent or done at U-Haul."""
from datetime import datetime, timedelta, timezone

import mail_fake
from test_uhaul_flow import _Flow, mail
from test_uhaul_mail_intake import OFFER, SENDER, ROADSIDE, _Intake

from app import mail_sync, uhaul
from app.dispatch_model import DispatchAudit, DispatchItem
from app.mail_model import MailThread
from app.models import RepairOrder
from app.uhaul import UhaulRequest


def _jobs(db):
    return db.query(RepairOrder).count()


class BidRuleTests(_Flow):
    """The rules in app/uhaul.py, with the clock held still."""

    def _new(self, minutes_old=1):
        self.post(mail(1, date=(datetime.now(timezone.utc) - timedelta(minutes=minutes_old)).isoformat()))
        return self.rows()[0].id

    def test_a_bid_saves_the_eta_and_makes_no_job_or_bill(self):
        rid = self._new()
        now = datetime.now(timezone.utc)
        with self.Session() as db:
            req = db.get(UhaulRequest, rid)
            uhaul.bid(db, req, "owner", "45", now=now)
            db.commit()
            req = db.get(UhaulRequest, rid)
            self.assertEqual((req.status, req.bid_eta_minutes, req.bid_by), ("bid", 45, "owner"))
            self.assertIsNone(req.repair_order_id)
            self.assertEqual(_jobs(db), 0)
            self.assertEqual(uhaul.eta_at(req).replace(tzinfo=timezone.utc) if uhaul.eta_at(req).tzinfo is None
                             else uhaul.eta_at(req), now + timedelta(minutes=45))
            b = uhaul.board(db, now)
            self.assertEqual([r.id for r in b["bids"]], [rid])
            self.assertEqual((b["new"], b["working"], b["billing"], b["submitted"]), ([], [], [], []))
            self.assertEqual(b["owed"], 0)

    def test_changing_the_eta_keeps_the_first_bid_time(self):
        rid = self._new()
        t0 = datetime.now(timezone.utc)
        with self.Session() as db:
            req = db.get(UhaulRequest, rid)
            uhaul.bid(db, req, "owner", 45, now=t0)
            uhaul.bid(db, req, "owner", 30, now=t0 + timedelta(minutes=10))
            db.commit()
            req = db.get(UhaulRequest, rid)
            self.assertEqual(req.bid_eta_minutes, 30)
            self.assertEqual(uhaul._aware(req.bid_at), t0)

    def test_bad_etas_are_refused(self):
        rid = self._new()
        with self.Session() as db:
            req = db.get(UhaulRequest, rid)
            for bad in ("", "0", "-5", "601", "abc", None, "4.5"):
                with self.assertRaises(ValueError, msg=bad):
                    uhaul.bid(db, req, "owner", bad)
            self.assertEqual(req.status, "new")

    def test_missed_only_with_no_bid_and_a_bid_expires_after_three_hours(self):
        rid = self._new(minutes_old=20)
        with self.Session() as db:
            req = db.get(UhaulRequest, rid)
            now = datetime.now(timezone.utc)
            self.assertEqual(uhaul.shown_status(req, now), "missed")  # 20 minutes, no bid
            uhaul.bid(db, req, "owner", 40, now=now - timedelta(minutes=5))
            db.commit()
            req = db.get(UhaulRequest, rid)
            self.assertEqual(uhaul.shown_status(req, now), "bid")  # a bid is never "missed"
            self.assertEqual(uhaul.shown_status(req, now + timedelta(hours=2, minutes=50)), "bid")
            later = now + timedelta(hours=3, minutes=1)
            self.assertEqual(uhaul.shown_status(req, later), "expired")
            self.assertEqual(req.status, "bid")  # only the label changes; the saved status stays
            b = uhaul.board(db, later)
            self.assertEqual(([r.id for r in b["closed"]], b["bids"]), ([rid], []))
            uhaul.take(db, req, "owner")  # U-Haul came back late and awarded it: still allowed
            db.commit()
            self.assertEqual(db.get(UhaulRequest, rid).status, "accepted")
            self.assertEqual(_jobs(db), 1)

    def test_lost_never_becomes_a_job_or_a_bill(self):
        rid = self._new()
        with self.Session() as db:
            req = db.get(UhaulRequest, rid)
            uhaul.bid(db, req, "owner", 45)
            uhaul.lost(db, req, "owner")
            db.commit()
            req = db.get(UhaulRequest, rid)
            self.assertEqual((req.status, req.decided_by), ("lost", "owner"))
            for step in (lambda: uhaul.take(db, req, "owner"), lambda: uhaul.bid(db, req, "owner", 30),
                         lambda: uhaul.lost(db, req, "owner")):
                with self.assertRaises(ValueError):
                    step()
            self.assertEqual(_jobs(db), 0)
            self.assertIsNone(req.repair_order_id)
            b = uhaul.board(db)
            self.assertEqual(([r.id for r in b["closed"]], b["billing"], b["submitted"], b["owed"]), ([rid], [], [], 0))
            self.assertIsNone(uhaul.home_summary(db))


class BidPageTests(_Flow):
    """The pages and buttons, as the owner taps them."""

    def setUp(self):
        super().setUp()
        self.post(mail(1))
        self.rid = self.rows()[0].id

    def test_new_offer_asks_for_a_bid_not_a_take(self):
        page = self.owner.get(f"/uhaul/{self.rid}").text
        self.assertIn('action="/uhaul/%d/bid"' % self.rid, page)
        self.assertIn('name="eta_minutes"', page)
        self.assertIn("We got it", page)
        self.assertIn("No job is made until U-Haul gives it to you", page)
        self.assertNotIn("I took it", page)
        listing = self.owner.get("/uhaul").text
        self.assertIn(f'href="/uhaul/{self.rid}#decide" data-act="bid"', listing)
        self.assertIn("Nothing becomes a job until U-Haul gives it to you", listing)

    def test_bid_then_we_got_it_opens_one_job(self):
        r = self.owner.post(f"/uhaul/{self.rid}/bid", data={"eta_minutes": "45"})
        self.assertEqual(r.status_code, 303)
        page = self.owner.get(r.headers["location"]).text
        self.assertIn("Bid saved.", page)
        self.assertIn("with a 45 min ETA. Waiting on U-Haul.", page)
        self.assertIn(f'action="/uhaul/{self.rid}/lost"', page)
        with self.Session() as db:
            self.assertEqual(_jobs(db), 0)
        listing = self.owner.get("/uhaul").text
        self.assertIn("Waiting on U-Haul · 1", listing)
        self.assertIn("Pat Example", listing)
        home = self.owner.get("/dashboard").text
        self.assertIn("1 waiting on U-Haul", home)
        r = self.owner.post(f"/uhaul/{self.rid}/take?back=list")
        self.assertEqual(r.status_code, 303)
        self.assertIn("note=taken", r.headers["location"])
        [row] = self.rows()
        self.assertEqual(row.status, "accepted")
        self.assertIsNotNone(row.repair_order_id)
        with self.Session() as db:
            self.assertEqual(_jobs(db), 1)
        self.assertEqual(self.owner.post(f"/uhaul/{self.rid}/take").status_code, 409)  # never a second job
        with self.Session() as db:
            self.assertEqual(_jobs(db), 1)

    def test_didnt_get_it_closes_with_no_job(self):
        self.owner.post(f"/uhaul/{self.rid}/bid", data={"eta_minutes": "60"})
        r = self.owner.post(f"/uhaul/{self.rid}/lost?back=list")
        self.assertEqual(r.status_code, 303)
        listing = self.owner.get(r.headers["location"]).text
        self.assertIn("Closed as lost. No job or bill was made.", listing)
        self.assertIn("Didn&#39;t get it", listing)  # under Closed
        self.assertNotIn("Waiting on U-Haul ·", listing)
        [row] = self.rows()
        self.assertEqual((row.status, row.repair_order_id), ("lost", None))
        with self.Session() as db:
            self.assertEqual(_jobs(db), 0)
        self.assertEqual(self.owner.post(f"/uhaul/{self.rid}/take").status_code, 409)

    def test_bad_eta_shows_an_error_and_saves_nothing(self):
        r = self.owner.post(f"/uhaul/{self.rid}/bid", data={"eta_minutes": "0"})
        self.assertEqual(r.status_code, 422)
        self.assertIn("ETA", r.text)
        self.assertEqual(self.rows()[0].status, "new")

    def test_tech_cannot_bid_or_mark_lost(self):
        tech = self.sign_in("tech")
        self.assertEqual(tech.post(f"/uhaul/{self.rid}/bid", data={"eta_minutes": "45"}).status_code, 403)
        self.assertEqual(tech.post(f"/uhaul/{self.rid}/lost").status_code, 403)
        self.assertEqual(self.rows()[0].status, "new")


class AlertTests(_Intake):
    """The email alert behind a U-Haul offer closes when it's answered, and old ones close by themselves."""

    def setUp(self):
        super().setUp()
        self.sync()

    def _offer(self, mid, thread, minutes_old):
        self.fake.add(mail_fake.raw_message(mid, thread, SENDER, ROADSIDE.replace("Pat", mid), f"Can you help? {OFFER}",
                                            when=self.now(minutes_old)))
        self.sync()

    def _open_alerts(self, db):
        return db.query(DispatchItem).filter(DispatchItem.status.in_(mail_sync.OPEN_STATUSES)).count()

    def test_bidding_closes_the_alert_and_keeps_its_record(self):
        self._offer("a1", "ta1", 2)
        [req] = self.requests()
        with self.Session() as db:
            self.assertEqual(self._open_alerts(db), 1)
        owner = self.sign_in("owner")
        self.assertEqual(owner.post(f"/uhaul/{req.id}/bid", data={"eta_minutes": "30"}).status_code, 303)
        with self.Session() as db:
            [item] = db.query(DispatchItem).all()  # still there, just closed
            self.assertEqual(item.status, "closed")
            self.assertTrue(db.query(DispatchAudit).filter(DispatchAudit.item_id == item.id,
                                                           DispatchAudit.action == "email_alert_closed").count())
        self.assertEqual(self.fake.sent, [])

    def test_old_uhaul_alerts_close_and_others_stay(self):
        self._offer("old1", "told1", 60 * 20)  # 20 hours old
        self._offer("new1", "tnew1", 2)
        now = datetime.now(timezone.utc)
        with self.Session() as db:
            self.assertEqual(self._open_alerts(db), 2)
            # a non-U-Haul alert just as old must be left alone
            other = MailThread(account_id=db.query(MailThread).first().account_id, gmail_thread_id="bills-1",
                               category="bills", last_at=now - timedelta(days=2), urgent=True)
            db.add(other)
            db.flush()
            db.add(DispatchItem(quo_conversation_id=mail_sync.alert_key(other), customer_phone="", category="email",
                                urgency="urgent", summary="bill", proposed_action="", status="needs_owner",
                                last_message_id="", created_at=now))
            db.commit()
            total = db.query(DispatchItem).count()
        page = self.sign_in("owner").get("/uhaul")  # opening the U-Haul page runs the sweep
        self.assertEqual(page.status_code, 200)
        with self.Session() as db:
            self.assertEqual(db.query(DispatchItem).count(), total)  # nothing deleted
            closed = db.query(DispatchItem).filter(DispatchItem.status == "closed").all()
            self.assertEqual(len(closed), 1)
            self.assertIn("old1", closed[0].summary)
            self.assertEqual(self._open_alerts(db), 2)  # the fresh U-Haul one and the bill
            self.assertEqual(mail_sync.close_stale_uhaul_alerts(db), 0)  # running again changes nothing
            self.assertEqual(db.query(UhaulRequest).count(), 2)  # the requests themselves stay
        self.assertEqual(self.fake.sent, [])
