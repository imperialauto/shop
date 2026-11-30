"""Port to port on mobile jobs: left shop, on site, work done, back at shop, by tap or by phone.
Made-up data only. Nothing is looked up on the real map and nothing texts or calls anyone."""
import os
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from test_agent_api import PASSWORD, _Setup

from app import port_times
from app.appointment_model import Appointment
from app.appointments import PHOENIX
from app.auth import hash_password
from app.models import Customer, RepairOrder, User, Vehicle

SITE = (33.5387, -112.1860)


class PortTimesTests(_Setup):
    def setUp(self):
        super().setUp()
        self.penv = patch.dict(os.environ, {"PORT_TIMES_ENABLED": "true"})
        self.penv.start()
        port_times._ready.clear()
        self.geo = patch("app.uhaul_location.geocode", return_value=SITE)
        self.geo.start()
        with self.Session() as db:
            db.add(User(id=3, username="tech", password_hash=hash_password(PASSWORD), role="tech"))
            db.commit()
        self.owner = self.sign_in("owner")

    def tearDown(self):
        self.geo.stop()
        self.penv.stop()
        port_times._ready.clear()
        super().tearDown()

    def job(self, location="mobile", when=None, address="4520 W Olive Ave, Glendale AZ 85302"):
        when = when or datetime.now(PHOENIX).replace(hour=12, minute=0, second=0, microsecond=0)
        with self.Session() as db:
            c = Customer(first_name="Pat", last_name="Example", phone="+15555550100", address=address)
            db.add(c)
            db.flush()
            v = Vehicle(customer_id=c.id, year=2015, make="Ford", model="F-150")
            db.add(v)
            db.flush()
            ro = RepairOrder(customer_id=c.id, vehicle_id=v.id, concern="No start", public_token=os.urandom(16).hex())
            db.add(ro)
            db.flush()
            db.add(Appointment(repair_order_id=ro.id, resource_id="bay-1", starts_at=when.astimezone(timezone.utc),
                               ends_at=(when + timedelta(hours=2)).astimezone(timezone.utc), status="confirmed",
                               location=location))
            db.commit()
            return ro.id

    def trip(self, ro_id):
        with self.Session() as db:
            return db.query(port_times.JobTrip).filter_by(repair_order_id=ro_id).first()

    def step(self, ro_id, to, client=None):
        return (client or self.owner).post(f"/ro/{ro_id}/trip/step", data={"to": to})

    def link(self):
        page = self.owner.post("/settings/phone-times", data={"user_id": "1", "label": "Jae's iPhone"})
        return re.search(r"/webhooks/phone/([A-Za-z0-9_-]{20,})/leave", page.text).group(1)

    def phone(self, token, event):
        return self.client.post(f"/webhooks/phone/{token}/{event}").json()["said"]

    # ------------------------------------------------ the card

    def test_card_shows_only_on_mobile_jobs_and_only_when_switched_on(self):
        mobile, shop = self.job(), self.job(location="shop")
        page = self.owner.get(f"/ro/{mobile}").text
        self.assertIn('id="trip"', page)
        self.assertIn("Leaving now", page)
        self.assertIn("4520 W Olive Ave", page)  # job site starts as the customer's address
        self.assertNotIn('id="trip"', self.owner.get(f"/ro/{shop}").text)
        with patch.dict(os.environ, {"PORT_TIMES_ENABLED": "false"}):
            port_times._ready.clear()
            self.assertNotIn('id="trip"', self.owner.get(f"/ro/{mobile}").text)
            self.assertEqual(self.step(mobile, "left").status_code, 503)

    def test_taps_go_in_order_and_give_port_to_port_and_travel(self):
        rid = self.job()
        tech = self.sign_in("tech")
        self.assertEqual(self.step(rid, "on_site", tech).status_code, 303)
        self.assertIn("Mark Left shop first", tech.get(f"/ro/{rid}").text)
        self.assertIsNone(self.trip(rid))
        for to in ("left", "on_site", "done", "back"):
            self.assertEqual(self.step(rid, to, tech).status_code, 303)
        trip = self.trip(rid)
        self.assertTrue(all((trip.left_at, trip.on_site_at, trip.done_at, trip.back_at)))
        self.assertIsNone(trip.auto_steps)
        start = datetime(2026, 11, 30, 9, 0, tzinfo=PHOENIX)
        fixed = {"left": start, "on_site": start + timedelta(minutes=35), "done": start + timedelta(minutes=125),
                 "back": start + timedelta(minutes=165)}
        r = self.owner.post(f"/ro/{rid}/trip/times", data={k: v.strftime("%Y-%m-%dT%H:%M") for k, v in fixed.items()})
        self.assertEqual(r.status_code, 303)
        page = self.owner.get(f"/ro/{rid}").text
        self.assertIn("2 h 45 min", page)        # port to port
        self.assertIn("Travel 1 h 15 min", page)  # 35 out + 40 back
        self.assertIn("$206.25", page)           # 1.25 h at the $165 mobile rate
        self.assertIn("Trip times saved", page)
        self.assertNotIn("Trip times saved", self.owner.get(f"/ro/{rid}").text)  # the note shows once

    def test_back_at_shop_can_skip_work_done_and_undo_walks_back(self):
        rid = self.job()
        for to in ("left", "on_site", "back"):
            self.step(rid, to)
        trip = self.trip(rid)
        self.assertIsNone(trip.done_at)
        self.assertIsNotNone(trip.back_at)
        self.assertIn("Mark Work done", self.owner.get(f"/ro/{rid}").text)
        self.step(rid, "undo")
        self.assertIsNone(self.trip(rid).back_at)
        self.step(rid, "undo")
        self.assertIsNone(self.trip(rid).on_site_at)

    def test_times_must_be_in_order(self):
        rid = self.job()
        self.step(rid, "left")
        r = self.owner.post(f"/ro/{rid}/trip/times", data={"left": "2026-11-30T10:00", "on_site": "2026-11-30T09:00"})
        self.assertEqual(r.status_code, 303)
        self.assertIn("have to go in order", self.owner.get(f"/ro/{rid}").text)
        self.assertIsNone(self.trip(rid).on_site_at)

    def test_on_site_marks_itself_only_at_the_job_site(self):
        rid = self.job()
        self.owner.get(f"/ro/{rid}")  # nothing to look up until a trip exists
        tech = self.sign_in("tech")
        lat, lng = SITE
        near = {"lat": lat + 0.001, "lng": lng, "accuracy": 20}
        self.assertEqual(tech.post(f"/ro/{rid}/trip/arrived", json=near).status_code, 409)  # not left yet
        self.assertEqual(tech.post(f"/ro/{rid}/trip/where", data={"location": "4520 W Olive Ave, Glendale AZ"}).status_code, 303)
        self.step(rid, "left", tech)
        self.assertIn('id="trip-geo"', tech.get(f"/ro/{rid}").text)
        far = tech.post(f"/ro/{rid}/trip/arrived", json={"lat": lat + 0.05, "lng": lng, "accuracy": 20})
        self.assertIn("miles", far.json()["said"])
        self.assertEqual(tech.post(f"/ro/{rid}/trip/arrived", json={**near, "accuracy": 900}).status_code, 409)
        ok = tech.post(f"/ro/{rid}/trip/arrived", json=near)
        self.assertEqual((ok.status_code, ok.json()["ok"]), (200, True))
        self.assertEqual(self.trip(rid).auto_steps, "on_site")
        self.assertIn("by phone", tech.get(f"/ro/{rid}").text)

    def test_address_off_the_map_falls_back_to_tapping(self):
        rid = self.job()
        with patch("app.uhaul_location.geocode", return_value=None):
            self.owner.post(f"/ro/{rid}/trip/where", data={"location": "off Carefree Hwy"})
        self.step(rid, "left")
        out = self.owner.post(f"/ro/{rid}/trip/arrived", json={"lat": 33.5, "lng": -112.1, "accuracy": 10})
        self.assertIn("Tap On site", out.json()["said"])

    # ------------------------------------------------ the phone's Shortcuts

    def test_phone_leaves_and_comes_back_on_the_one_mobile_job(self):
        token = self.link()
        self.assertIn("nothing changed", self.phone(token, "leave"))
        rid = self.job()
        self.job(location="shop")  # a shop job never counts
        self.job(when=datetime.now(PHOENIX) + timedelta(days=2))  # nor one booked for another day
        self.assertIn("Left the shop for job", self.phone(token, "leave"))
        self.assertEqual(self.trip(rid).auto_steps, "left")
        self.assertIn("nothing changed", self.phone(token, "leave"))  # already left
        self.assertIn("Back at the shop", self.phone(token, "back"))  # no Work done needed on a mobile job
        trip = self.trip(rid)
        self.assertEqual(trip.auto_steps, "back,left")
        self.assertIn("No trip is out", self.phone(token, "back"))

    def test_phone_changes_nothing_when_two_jobs_fit(self):
        token = self.link()
        a, b = self.job(), self.job()
        self.assertIn("2 mobile jobs", self.phone(token, "leave"))
        self.assertIsNone(self.trip(a))
        self.step(a, "left")
        self.step(b, "left")
        self.assertIn("2 trips are out", self.phone(token, "back"))
        self.assertIsNone(self.trip(a).back_at)

    def test_a_cancelled_or_closed_job_is_never_left_for(self):
        token = self.link()
        rid = self.job()
        with self.Session() as db:
            db.get(RepairOrder, rid).status = "cancelled"
            db.commit()
        self.assertIn("nothing changed", self.phone(token, "leave"))

    def test_nothing_reaches_out(self):
        with patch("httpx.AsyncHTTPTransport.handle_async_request") as a, patch("httpx.HTTPTransport.handle_request") as b:
            rid = self.job()
            token = self.link()
            self.phone(token, "leave")
            for to in ("on_site", "done"):
                self.step(rid, to)
            self.phone(token, "back")
            self.owner.get(f"/ro/{rid}")
        a.assert_not_called()
        b.assert_not_called()

    def test_preview_seeds_one_made_up_mobile_job_for_today(self):
        from app import preview_seed
        with patch.object(preview_seed, "SessionLocal", self.Session):
            with patch.object(preview_seed, "preview_mode", return_value=False):
                self.assertEqual(preview_seed.seed_mobile(), 0)
            with patch.object(preview_seed, "preview_mode", return_value=True):
                self.assertEqual(preview_seed.seed_mobile(), 1)
                self.assertEqual(preview_seed.seed_mobile(), 0)
        with self.Session() as db:
            [appt] = db.query(Appointment).all()
        self.assertEqual(appt.location, "mobile")
        self.assertIn('id="trip"', self.owner.get(f"/ro/{appt.repair_order_id}").text)


if __name__ == "__main__":
    unittest.main()
