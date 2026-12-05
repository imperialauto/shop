"""Techs who get jobs by text: adding one, the J rename, links-only logins, the Text job link button, the tech's
one-job page and the tick that hands the text to the messaging service. Made-up people in a private database;
nothing is texted."""
import html
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import port_times, tech_links
from app.appointment_model import Appointment
from app.auth import hash_password
from app.database import Base, get_db
from app.dispatch_model import DispatchOutbound
from app.main import app
from app.models import Customer, LineItem, RepairOrder, RoAttachment, User, Vehicle
from app.permissions import allowed
from app.routes import internal_messaging

PASSWORD = "fixture-password-1"
KEY = "fixture-internal-key"
TECH_CELL = "+16025550142"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class TechLinkTests(unittest.TestCase):
    def setUp(self):
        tech_links._ready.clear()
        port_times._ready.clear()
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = override
        self.read_only = app.state.read_only
        app.state.read_only = False
        for p in (patch.object(internal_messaging, "INTERNAL_API_KEY", KEY),
                  patch.dict(os.environ, {"PORT_TIMES_ENABLED": "true"})):
            p.start()
            self.addCleanup(p.stop)
        with self.Session() as db:
            db.add(User(id=1, username="admin", full_name="Admin", password_hash=hash_password(PASSWORD), role="owner"))
            db.add(User(id=2, username="rico", full_name="Rico", password_hash=hash_password(PASSWORD), role="tech"))
            db.add(User(id=3, username="julie", full_name="Julie", password_hash=hash_password(PASSWORD), role="office"))
            db.add(Customer(id=1, first_name="Dana", last_name="Fixture", phone="+16025550111",
                            address="12345 W El Mirage Rd, El Mirage, AZ"))
            db.add(Vehicle(id=1, customer_id=1, year=2008, make="Volvo", model="S80"))
            db.add(RepairOrder(id=23, customer_id=1, vehicle_id=1, status="diagnosing", public_token="tok23",
                               concern="No crank, headlights won't stay on. Call me at 602-555-0111. Quoted $150."))
            db.add(LineItem(repair_order_id=23, description="Battery load test", quantity=1, unit_price=150))
            db.add(Appointment(repair_order_id=23, resource_id="mobile", location="mobile", status="confirmed",
                               starts_at=datetime.now(timezone.utc) + timedelta(hours=1),
                               ends_at=datetime.now(timezone.utc) + timedelta(hours=2)))
            db.commit()
        self.owner = self.sign_in("admin")

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()
        tech_links._ready.clear()

    def sign_in(self, username, password=PASSWORD):
        client = TestClient(app, follow_redirects=False)
        response = client.post("/login", data={"username": username, "password": password})
        self.assertEqual(response.status_code, 302, response.text[:300])
        return client

    def add_alex(self):
        r = self.owner.post("/settings/users/add-tech",
                            data={"full_name": "Alex", "phone": "(602) 555-0142", "company": "Legacy Mobile Solutions"})
        self.assertEqual(r.status_code, 303)
        self.assertIn("user_saved=tech", r.headers["location"])
        with self.Session() as db:
            return db.query(User).filter(User.full_name == "Alex").one().id

    def assign(self, tech_id):
        r = self.owner.post("/ro/23/assign", data={"assigned_tech_id": str(tech_id)})
        self.assertEqual(r.status_code, 302)

    def text_link(self, client=None):
        r = (client or self.owner).post("/ro/23/text-tech-link")
        self.assertEqual(r.status_code, 303)
        return html.unescape((client or self.owner).get("/ro/23").text)

    def tick(self):
        return self.owner.post("/internal/dispatch/tick?followups=false&confirmations=false",
                               headers={"X-Internal-Key": KEY}).json()

    # ---------------------------------------------------------------- Team

    def test_owner_renames_admin_to_j(self):
        r = self.owner.post("/settings/users/1/edit", data={"full_name": "J"})
        self.assertIn("user_saved=name", r.headers["location"])
        with self.Session() as db:
            me = db.get(User, 1)
            self.assertEqual((me.full_name, me.username, me.role), ("J", "admin", "owner"))
        # His session survives the rename, and the job's Tech dropdown now reads J.
        self.assign(1)
        page = self.owner.get("/ro/23").text
        self.assertIn('selected>J</option>', page)
        self.assertNotIn(">Admin</option>", page)

    def test_added_tech_shows_in_dropdown_with_company_and_cannot_sign_in(self):
        alex = self.add_alex()
        page = self.owner.get("/ro/23").text
        self.assertIn(f'<option value="{alex}" >Alex · Legacy Mobile Solutions</option>', page)
        self.assertIn('<option value="add">+ Add a tech</option>', page)
        settings = self.owner.get("/settings").text
        self.assertIn("Legacy Mobile Solutions · (602) 555-0142", settings)
        self.assertIn("Text links only", settings)
        with self.Session() as db:
            alex_user = db.get(User, alex)
            contact = db.get(tech_links.TechContact, alex)
            self.assertEqual((alex_user.role, contact.phone, contact.links_only), ("tech", TECH_CELL, True))
            username = alex_user.username
        client = TestClient(app, follow_redirects=False)
        refused = client.post("/login", data={"username": username, "password": "anything-at-all-1"})
        self.assertEqual(refused.status_code, 200)
        self.assertIn("Invalid username or password", refused.text)

    def test_add_tech_checks_the_cell(self):
        for phone, said in (("", "Type the tech's cell"), ("555", "doesn't look right")):
            r = self.owner.post("/settings/users/add-tech", data={"full_name": "Alex", "phone": phone}, follow_redirects=True)
            self.assertIn(said, html.unescape(r.text))
        self.add_alex()
        r = self.owner.post("/settings/users/add-tech", data={"full_name": "Other", "phone": TECH_CELL}, follow_redirects=True)
        self.assertIn("already on another tech", html.unescape(r.text))

    def test_only_the_owner_manages_techs(self):
        office = self.sign_in("julie")
        for path in ("/settings/users/add-tech", "/settings/users/2/edit"):
            r = office.post(path, data={"full_name": "X", "phone": TECH_CELL})
            self.assertIn(r.status_code, (302, 303, 403))
            self.assertNotIn("user_saved", r.headers.get("location", ""))
        with self.Session() as db:
            self.assertEqual(db.get(User, 2).full_name, "Rico")
            self.assertEqual(db.query(tech_links.TechContact).count(), 0)

    def test_switching_rico_to_links_only_ends_his_login(self):
        rico_client = self.sign_in("rico")
        self.assertEqual(rico_client.get("/my-day").status_code, 200)
        r = self.owner.post("/settings/users/2/edit",
                            data={"full_name": "Rico", "phone": "602-555-0177", "links_only": "on"})
        self.assertIn("user_saved=links_only", r.headers["location"])
        self.assertIn(rico_client.get("/my-day").status_code, (302, 303, 401))  # signed out
        refused = TestClient(app, follow_redirects=False).post("/login", data={"username": "rico", "password": PASSWORD})
        self.assertIn("Invalid username or password", refused.text)
        with self.Session() as db:
            self.assertTrue(db.get(User, 2).is_active)  # still in the dropdown
        self.assertIn('<option value="2" >Rico</option>', self.owner.get("/ro/23").text)
        # A password reset gives the login back.
        self.owner.post("/settings/users/2/reset-password", data={"new_password": "fixture-password-9"})
        back = TestClient(app, follow_redirects=False).post("/login", data={"username": "rico", "password": "fixture-password-9"})
        self.assertEqual(back.status_code, 302)

    def test_links_only_needs_a_cell(self):
        r = self.owner.post("/settings/users/2/edit", data={"full_name": "Rico", "links_only": "on"}, follow_redirects=True)
        self.assertIn("needs a cell", html.unescape(r.text))
        self.assertEqual(TestClient(app, follow_redirects=False).post(
            "/login", data={"username": "rico", "password": PASSWORD}).status_code, 302)

    # ---------------------------------------------------------------- Text job link

    def test_text_job_link_goes_to_the_right_tech_with_the_right_job_and_no_prices(self):
        alex = self.add_alex()
        self.assign(alex)
        page = self.text_link()
        self.assertIn("Job link queued to text Alex from the shop line.", page)
        self.assertIn("Link to Alex", page)
        out = self.tick()
        self.assertEqual(len(out["techLinks"]), 1)
        sent = out["techLinks"][0]
        self.assertEqual(sent["phone"], TECH_CELL)
        text = sent["text"]
        url = text.split("Job details and address: ", 1)[1].split(" ", 1)[0]
        self.assertTrue(url.startswith("https://imperialautophx.com/t/"), url)
        self.assertEqual(text.replace(url, "LINK"),
                         "Hi Alex, it's Jae at Imperial Auto Care. Job #23: 2008 Volvo S80, mobile on W El Mirage Rd. "
                         "No crank, headlights won't stay on. Job details and address: LINK Reply here with what you find. Jae")
        # Handed over once; the wording with the link is gone from the database after that.
        self.assertEqual(self.tick()["techLinks"], [])
        with self.Session() as db:
            link = db.query(tech_links.TechJobLink).one()
            self.assertIsNone(link.pending_text)
            self.assertEqual(db.query(DispatchOutbound).filter_by(kind="tech_link").one().status, "reserved")

        # The tech's page: right job, address, first name, no prices, no customer phone.
        token = url.rsplit("/", 1)[1]
        tech = TestClient(app, follow_redirects=False)
        job = tech.get(f"/t/{token}")
        self.assertEqual(job.status_code, 200)
        self.assertEqual(job.headers.get("x-robots-tag"), "noindex, nofollow")
        # same-origin, not no-referrer: with no-referrer a phone labels the page's own forms "null" and they're refused.
        self.assertEqual(job.headers.get("referrer-policy"), "same-origin")
        shown_text = html.unescape(job.text).replace(token, "LINK")
        for shown in ("Job #23 for Alex", "2008 Volvo S80", "12345 W El Mirage Rd", "Customer: Dana", "On the way",
                      "No crank, headlights won't stay on"):
            self.assertIn(shown, shown_text)
        for hidden in ("$", "150", "602-555-0111", "Fixture", "Battery load test", "Quoted"):
            self.assertNotIn(hidden, shown_text)

        # Trip, note and photo all land on job 23 as Alex.
        tech.post(f"/t/{token}/step", data={"to": "left"})
        tech.post(f"/t/{token}/step", data={"to": "on_site"})
        tech.post(f"/t/{token}/note", data={"note": "Battery tested bad, 9.8V. Alternator fine."})
        tech.post(f"/t/{token}/photo", files={"files": ("test.png", PNG, "image/png")})
        after = html.unescape(tech.get(f"/t/{token}").text)
        self.assertIn("Photo sent to the shop.", after)
        self.assertIn("Battery tested bad", after)
        with self.Session() as db:
            ro = db.get(RepairOrder, 23)
            self.assertIn("Alex] Battery tested bad, 9.8V. Alternator fine.", ro.tech_notes)
            trip = port_times.trip_for(db, ro)
            self.assertIsNotNone(trip.left_at)
            self.assertIsNotNone(trip.on_site_at)
            self.assertEqual(trip.updated_by, "Alex")
            pic = db.query(RoAttachment).one()
            self.assertEqual((pic.repair_order_id, pic.visibility, pic.uploaded_by), (23, "internal", "Alex"))

    def test_link_stops_when_tech_changes_job_closes_or_a_new_link_goes(self):
        alex = self.add_alex()
        self.assign(alex)
        self.text_link()
        token = self.tick()["techLinks"][0]["text"].split("/t/", 1)[1].split(" ", 1)[0]
        anyone = TestClient(app, follow_redirects=False)
        self.assertEqual(anyone.get(f"/t/{token}").status_code, 200)
        self.assertEqual(anyone.get(f"/t/{token[:-2]}xx").status_code, 404)
        self.assign(2)  # taken off the job
        self.assertEqual(anyone.get(f"/t/{token}").status_code, 404)
        self.assertEqual(anyone.post(f"/t/{token}/note", data={"note": "late"}).status_code, 404)
        self.assign(alex)
        self.assertEqual(anyone.get(f"/t/{token}").status_code, 200)
        self.text_link()  # a new link replaces the old one
        self.assertEqual(anyone.get(f"/t/{token}").status_code, 404)
        new = self.tick()["techLinks"][0]["text"].split("/t/", 1)[1].split(" ", 1)[0]
        self.assertEqual(anyone.get(f"/t/{new}").status_code, 200)
        with self.Session() as db:
            db.get(RepairOrder, 23).status = "delivered"
            db.commit()
        self.assertEqual(anyone.get(f"/t/{new}").status_code, 404)

    def test_link_queued_then_tech_changed_is_never_sent(self):
        alex = self.add_alex()
        self.assign(alex)
        self.text_link()
        self.assign(2)
        self.assertEqual(self.tick()["techLinks"], [])
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).filter_by(kind="tech_link").one().status, "skipped")

    def test_no_text_without_a_cell_or_from_a_tech_login(self):
        self.assign(2)  # Rico, no cell yet
        page = html.unescape(self.owner.get("/ro/23").text)
        self.assertIn("Add Rico's cell in Settings > Team first.", page)
        self.assertNotIn("Text job link to Rico", page)
        r = self.owner.post("/ro/23/text-tech-link", follow_redirects=True)
        self.assertIn("Add Rico's cell", html.unescape(r.text))
        self.assertEqual(self.tick()["techLinks"], [])
        rico = self.sign_in("rico")
        self.assertIn(rico.post("/ro/23/text-tech-link").status_code, (302, 303, 403))
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).count(), 0)

    def test_office_can_text_the_link(self):
        alex = self.add_alex()
        self.assign(alex)
        office = self.sign_in("julie")
        self.assertIn("Text job link to Alex", office.get("/ro/23").text)
        self.text_link(office)
        self.assertEqual(self.tick()["techLinks"][0]["phone"], TECH_CELL)

    def test_tech_reply_never_gets_a_customer_auto_reply(self):
        alex = self.add_alex()
        r = self.owner.post("/internal/dispatch/intake", headers={"X-Internal-Key": KEY},
                            json={"conversationId": "CNtech", "messageId": "m1", "phone": TECH_CELL,
                                  "body": "Battery is bad, need a group 48"})
        body = r.json()
        self.assertTrue(body.get("tech"))
        self.assertIsNone(body["autoReply"])

    def test_public_path_and_everything_off_before_the_migration(self):
        self.assertTrue(allowed(None, "GET", "/t/abc"))
        self.assertTrue(allowed(None, "POST", "/t/abc/note"))
        self.assertFalse(allowed("office", "GET", "/tee"))
        with self.engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE tech_job_links")
            conn.exec_driver_sql("DROP TABLE tech_contacts")
        tech_links._ready.clear()
        self.assign(2)
        page = self.owner.get("/ro/23").text
        self.assertNotIn("Text job link", page)
        self.assertNotIn("+ Add a tech", page)
        self.assertIn('<option value="2" selected>Rico</option>', page)
        self.assertNotIn("Add a Tech", self.owner.get("/settings").text)
        self.assertEqual(TestClient(app).get("/t/" + "a" * 32).status_code, 404)
        self.assertEqual(self.tick().get("techLinks"), [])
        # The J rename still works without the new tables.
        self.owner.post("/settings/users/1/edit", data={"full_name": "J"})
        with self.Session() as db:
            self.assertEqual(db.get(User, 1).full_name, "J")
        # And a tech login still signs in.
        self.assertEqual(TestClient(app, follow_redirects=False).post(
            "/login", data={"username": "rico", "password": PASSWORD}).status_code, 302)


if __name__ == "__main__":
    unittest.main()
