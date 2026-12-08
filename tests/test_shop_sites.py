"""Each shop's own public site: booking page, estimate requests and instant price land in that shop only.
Made-up data, private database, nothing is sent."""
import json
import os
import socket
import tempfile
import unittest
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app import appointments, business_settings, public_site, canned_jobs, instant_quote, launch_offer, shop_settings, tenancy
from app.appointment_model import Appointment
from app.auth import hash_password
from app.database import Base, get_db
from app.dispatch_model import DispatchItem
from app.lead_model import ServiceLead
from app.main import app
from app.models import Communication, Customer, LineItem, RepairOrder, User, Vehicle
from app.routes import public_site as public_routes
from app.routes import shop_signup
from app.shop_model import Shop

PASSWORD = "fixture-password-1"
ESTIMATE = {"first_name": "Testy", "last_name": "Sampleton", "phone": "(602) 555-0142", "email": "testy@example.com",
            "contact_method": "text", "service_line": "diesel", "where": "shop", "year": "2012", "make": "Ford",
            "model": "F-250", "vin": "1FTFW1ET5DFC10312", "mileage": "182,000",
            "description": "Made-up test: hard start when cold, white smoke for a minute."}


def no_network(*_args, **_kwargs):
    raise AssertionError("A website request tried to reach the network.")


class ShopSiteTests(unittest.TestCase):
    def setUp(self):
        # A file, not one shared in-memory connection: shop settings are read on their own connection, as in production.
        self.folder = tempfile.TemporaryDirectory()
        self.engine = create_engine(f"sqlite:///{self.folder.name}/shops.db", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = override
        self.read_only = app.state.read_only
        app.state.read_only = False
        self.patches = [patch("app.database.SessionLocal", self.Session), patch("app.business_settings.SessionLocal", self.Session)]
        for p in self.patches:
            p.start()
        business_settings.clear_cache()
        shop_settings.clear_cache()
        public_routes.limiter.seen.clear()
        shop_signup._recent.clear()
        settings = {"tax_rate": "0.086", "labor_rates": json.dumps({"shop": 120, "mobile": 140}),
                    "shop_hours": json.dumps({"0": ["08:00", "17:00"]}),
                    "site_address": json.dumps({"city": "Mesa", "region": "AZ", "email": "desk@example.com"})}
        with self.Session() as db, tenancy.all_shops():
            if db.get(Shop, 1) is None:
                db.add(Shop(id=1, slug="imperial", name="Imperial Auto Care", kind="both"))
            db.add(Shop(id=2, slug="desert-mobile-fix", name="Desert Mobile Fix", kind="mobile", phone="6025550199",
                        is_test=True, settings_json=json.dumps(settings)))
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner", shop_id=1))
            db.add(User(id=2, username="desertfix", password_hash=hash_password(PASSWORD), role="owner", shop_id=2))
            db.commit()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        business_settings.clear_cache()
        shop_settings.clear_cache()
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()
        self.folder.cleanup()

    def env(self, **extra):
        return patch.dict(os.environ, {"MULTI_SHOP_ENABLED": "true", "PUBLIC_FORMS_ENABLED": "true", **extra})

    def visitor(self, slug="desert-mobile-fix"):
        client = TestClient(app, follow_redirects=False)
        response = client.get(f"/s/{slug}")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/site/")
        return client

    def test_shop_link_is_closed_while_shops_are_off(self):
        client = TestClient(app, follow_redirects=False)
        self.assertEqual(client.get("/s/desert-mobile-fix").status_code, 404)
        with self.env():
            self.assertEqual(client.get("/s/no-such-shop").status_code, 404)

    def test_other_shop_site_shows_its_own_name_and_never_imperials(self):
        with self.env():
            client = self.visitor()
            home = client.get("/site/")
            self.assertEqual(home.status_code, 200)
            self.assertIn("Desert Mobile Fix", home.text)
            self.assertIn("Mesa, AZ", home.text)
            self.assertIn("(602) 555-0199", home.text)
            self.assertIn("desk@example.com", home.text)
            for imperial in ("Imperial Auto Care", "(480) 914-4144", "Glendale", "application/ld+json", "Launch offer",
                             "stars on Google", "Trey J.", "Roadside and mobile diesel"):
                self.assertNotIn(imperial, home.text)
            contact = client.get("/site/contact")
            self.assertEqual(contact.status_code, 200)
            self.assertNotIn("Imperial Auto Care", contact.text)
            for path in ("/site/services", "/site/pricing", "/site/faq", "/site/our-work", "/site/roadside"):
                self.assertEqual(client.get(path).status_code, 303, path)
            self.assertEqual(client.get("/site/book").status_code, 200)
            # Back to Imperial's site from the same browser.
            client.get("/s/imperial")
            back = client.get("/site/").text
            self.assertIn("Imperial Auto Care", back)
            self.assertIn("stars on Google", back)  # Imperial's own reviews stay on Imperial's site

    def test_estimate_request_lands_in_that_shop_only_and_sends_nothing(self):
        with self.env(), patch.object(socket.socket, "connect", no_network):
            client = self.visitor()
            response = client.post("/site/estimate", data=ESTIMATE)
            self.assertEqual(response.status_code, 303, response.text)
        with self.Session() as db, tenancy.all_shops():
            orders = db.query(RepairOrder).all()
            self.assertEqual([o.shop_id for o in orders], [2])
            self.assertEqual({i.shop_id for i in db.query(DispatchItem).all()}, {2})
            self.assertEqual({lead.shop_id for lead in db.query(ServiceLead).all()} - {2}, set())
            self.assertEqual(db.query(Communication).count(), 0)
        with patch.dict(os.environ, {"MULTI_SHOP_ENABLED": "true"}), self.Session() as db, tenancy.use_shop(1):
            self.assertEqual(db.query(DispatchItem).count(), 0)  # nothing on Imperial's Needs-you list
            self.assertEqual(db.query(RepairOrder).count(), 0)

    def test_imperials_offer_price_book_and_calendar_stay_off_other_shops(self):
        with self.env(INSTANT_QUOTES_ENABLED="true"), tenancy.use_shop(2):
            self.assertFalse(launch_offer.config()["on"])
            self.assertEqual(instant_quote.jobs(), [])
            self.assertEqual(instant_quote.starting_book(), [])  # "Back to defaults" never fills in Imperial's prices
            self.assertEqual(canned_jobs.packages(), [])
            self.assertEqual(public_routes.calendar_busy(__import__("datetime").datetime.now()), [])
        with self.env(INSTANT_QUOTES_ENABLED="true"), tenancy.use_shop(1):
            self.assertTrue(instant_quote.jobs())
            self.assertTrue(instant_quote.starting_book())
            self.assertTrue(canned_jobs.packages())

    def test_instant_price_uses_the_shops_own_rate_and_tax(self):
        book = [{"key": "starter", "name": "Starter replacement", "hours": 1.5, "labor": None, "parts": 200.0, "rate": "shop"}]
        with self.env(INSTANT_QUOTES_ENABLED="true"), self.Session() as db, tenancy.use_shop(2):
            business_settings.save(db, instant_quote.SETTING, json.dumps(book), "user:2")
            db.commit()
            business_settings.clear_cache()
            job = instant_quote.find("starter")
            self.assertIsNotNone(job)
            quote = instant_quote.price(db, job, 2015, "Ford", "F-150")
            self.assertEqual(quote.rate, 120)
            self.assertAlmostEqual(quote.tax, round(quote.parts * 0.086, 2))
        with self.env(INSTANT_QUOTES_ENABLED="true"), tenancy.use_shop(1):
            self.assertIsNone(instant_quote.find("starter"))  # Imperial's price book is untouched

    def test_owner_sets_address_and_online_booking_prices(self):
        with self.env():
            client = TestClient(app, follow_redirects=False)
            self.assertIn(client.post("/login", data={"username": "desertfix", "password": PASSWORD}).status_code, (302, 303))
            page = client.get("/shop/setup")
            self.assertEqual(page.status_code, 200)
            self.assertIn("/s/desert-mobile-fix", page.text)
            form = {"name": "Desert Mobile Fix", "kind": "mobile", "timezone": "America/Phoenix", "phone": "6025550199",
                    "tax_percent": "8.6", "open_0": "on", "opens_0": "08:00", "closes_0": "17:00",
                    "site_street": "10 Test Way", "site_city": "Mesa", "site_region": "AZ", "site_postal": "85201",
                    "site_email": "desk@example.com", "price_diagnostic": "95", "minutes_diagnostic": "60",
                    "mobile_diagnostic": "on", "price_ac-check": "", "minutes_ac-check": "60"}
            for key in __import__("app.pricing", fromlist=["RATE_LABELS"]).RATE_LABELS:
                form[f"rate_{key}"] = "120"
            saved = client.post("/shop/setup", data=form)
            self.assertEqual(saved.headers["location"], "/shop/setup?saved=1")
            bad = client.post("/shop/setup", data={**form, "site_email": "not-an-email"})
            self.assertEqual(bad.headers["location"], "/shop/setup?error=email")
        business_settings.clear_cache()
        with patch.dict(os.environ, {"MULTI_SHOP_ENABLED": "true"}), tenancy.use_shop(2):
            details = shop_settings.business(2)
            self.assertEqual((details["street"], details["postal"]), ("10 Test Way", "85201"))
            services = json.loads(business_settings.raw("booking_services"))
            self.assertEqual(services["diagnostic"], {"minutes": 60, "price_type": "exact", "mobile": True, "price": 95.0})
            self.assertNotIn("price", services["ac-check"])
        with patch.dict(os.environ, {"MULTI_SHOP_ENABLED": "true"}), tenancy.use_shop(1):
            self.assertNotEqual(business_settings.raw("booking_services"), json.dumps(services))

    def test_new_shop_gets_online_booking_times_from_its_hours(self):
        signup = {"name": "Valley Wrench", "kind": "shop", "phone": "", "timezone": "America/Phoenix", "owner_name": "",
                  "username": "valleywrench", "password": PASSWORD, "password_again": PASSWORD, "shop_rate": "110",
                  "tax_percent": "8"}
        with self.env(SHOP_SIGNUP_ENABLED="true"):
            response = TestClient(app, follow_redirects=False).post("/start-shop", data=signup)
            self.assertEqual(response.status_code, 303)
        with self.Session() as db, tenancy.all_shops():
            shop = db.query(Shop).filter(Shop.slug == "valley-wrench").one()
            self.assertEqual(json.loads(json.loads(shop.settings_json)["booking_auto_times"]),
                             shop_signup.STARTING_AUTO_TIMES)

    # Monday December 7, 2026 at 8:00 AM in New York (Eastern standard time), which is 6:00 AM in Phoenix.
    MONDAY_8_EASTERN = datetime(2026, 12, 7, 13, 0, tzinfo=timezone.utc)

    @staticmethod
    def next_monday_8_eastern():
        """8:00 AM New York time on the next Monday, so a job's upcoming visit is always still upcoming."""
        new_york = ZoneInfo("America/New_York")
        today = datetime.now(new_york).date()
        monday = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
        return datetime(monday.year, monday.month, monday.day, 8, 0, tzinfo=new_york).astimezone(timezone.utc)

    def move_shop_east(self):
        with self.Session() as db, tenancy.all_shops():
            shop = db.get(Shop, 2)
            shop.timezone = "America/New_York"
            values = json.loads(shop.settings_json)
            values["booking_auto_times"] = json.dumps(shop_signup.STARTING_AUTO_TIMES)
            shop.settings_json = json.dumps(values)
            db.commit()
        shop_settings.clear_cache()
        business_settings.clear_cache()

    def add_shop_job(self, shop_id=2, token="desert-private-link-0001"):
        with self.Session() as db, tenancy.all_shops():
            customer = Customer(first_name="Testy", last_name="Sampleton", phone="6025550142", shop_id=shop_id)
            db.add(customer)
            db.flush()
            vehicle = Vehicle(customer_id=customer.id, year=2012, make="Ford", model="F-250", shop_id=shop_id)
            db.add(vehicle)
            db.flush()
            order = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status="waiting_approval",
                                concern="Made-up test job.", public_token=token, shop_id=shop_id)
            db.add(order)
            db.flush()
            db.add(LineItem(repair_order_id=order.id, item_type="labor", description="Made-up test labor",
                            quantity=1, unit_price=100, approval="pending", shop_id=shop_id))
            visit = self.next_monday_8_eastern()  # the status page shows only visits still to come
            db.add(Appointment(repair_order_id=order.id, resource_id="bay-1", starts_at=visit,
                               ends_at=visit + timedelta(hours=1), status="confirmed", shop_id=shop_id))
            db.commit()
            return order.id

    def test_booking_times_follow_the_shops_own_time_zone(self):
        self.move_shop_east()
        sunday_night = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        with self.env(), self.Session() as db, tenancy.use_shop(2):
            self.assertEqual(shop_settings.zone().key, "America/New_York")
            self.assertEqual(shop_settings.zone_label(), "Eastern time")
            first = public_routes.generated_openings(sunday_night)[0]
            self.assertEqual(first.starts_at, self.MONDAY_8_EASTERN)  # 8 AM where the shop is, not 8 AM Phoenix
            self.assertIsNotNone(public_routes.resolve_opening(db, first.id))
            window = appointments.AppointmentWindow(self.MONDAY_8_EASTERN, self.MONDAY_8_EASTERN + timedelta(hours=1), "bay-1")
            self.assertTrue(public_routes.fits(db, window, []))
            early = appointments.AppointmentWindow(self.MONDAY_8_EASTERN - timedelta(hours=1), self.MONDAY_8_EASTERN, "bay-1")
            self.assertFalse(public_routes.fits(db, early, []))  # 7 AM Eastern is before the shop opens
        with self.env(), tenancy.use_shop(1):
            self.assertEqual(shop_settings.zone().key, "America/Phoenix")  # Imperial stays on Arizona time
            self.assertEqual(shop_settings.zone_label(), "Arizona time")
        with self.env(), tenancy.use_shop(2):  # the booking page and its receipt name the zone next to each time
            self.assertEqual(public_site.business()["time_label"], "Eastern time")

    def test_status_link_shows_the_jobs_own_shop_and_time_zone(self):
        self.move_shop_east()
        order_id = self.add_shop_job()
        with self.env():
            client = TestClient(app, follow_redirects=False)  # a customer with no session, straight from a text
            page = client.get("/status/desert-private-link-0001")
            self.assertEqual(page.status_code, 200, page.text[:300])
            self.assertIn("Desert Mobile Fix", page.text)
            self.assertIn("(602) 555-0199", page.text)
            monday = self.next_monday_8_eastern().astimezone(ZoneInfo("America/New_York"))
            self.assertIn(f"Mon {monday:%b} {monday.day}, 8:00 AM (Eastern time)", page.text)
            self.assertIn('href="/s/desert-mobile-fix"', page.text)
            for imperial in ("Imperial Auto Care", "(480) 914-4144", "Glendale", "Arizona time"):
                self.assertNotIn(imperial, page.text)
            # Imperial's own pay details (Zelle, Apple Pay) never show on another shop's job page, and the
            # bill PDF, which carries Imperial's letterhead, isn't offered there.
            for pay in ("Zelle", "Apple Pay", "bill.pdf"):
                self.assertNotIn(pay, page.text)
            self.assertEqual(client.get("/status/desert-private-link-0001/bill.pdf").status_code, 404)
            visit = client.get("/status/desert-private-link-0001/visit.ics")
            self.assertEqual(visit.status_code, 200)
            self.assertIn(f"SUMMARY:Desert Mobile Fix visit\\, WEB-{order_id}", visit.text)
            self.assertIn("LOCATION:Mesa\\, AZ", visit.text)
            self.assertNotIn("Imperial", visit.text)
            self.assertIn("desert-mobile-fix-WEB-", visit.headers["content-disposition"])

    def test_signing_link_shows_the_jobs_own_shop_and_sends_nothing(self):
        self.add_shop_job()
        with self.env(), patch.object(socket.socket, "connect", no_network):
            client = TestClient(app, follow_redirects=False)
            page = client.get("/sign/ro/desert-private-link-0001")
            self.assertEqual(page.status_code, 200, page.text[:300])
            self.assertIn("I authorize Desert Mobile Fix", page.text)
            self.assertNotIn("Imperial Auto Care", page.text)
            with self.Session() as db, tenancy.all_shops():
                line = db.query(LineItem).one()
            done = client.post("/sign/ro/desert-private-link-0001", data={
                f"line_{line.id}": "approved", "approved_by": "Testy Sampleton", "signature_data": "data:image/png;base64,AAAA"})
            self.assertEqual(done.status_code, 200, done.text[:300])
            self.assertIn("Desert Mobile Fix", done.text)
        with self.Session() as db, tenancy.all_shops():
            self.assertEqual(db.query(LineItem).one().approval, "approved")
            self.assertEqual({i.shop_id for i in db.query(DispatchItem).all()} - {2}, set())  # no deposit text, nothing on Imperial's list
            self.assertEqual(db.query(Communication).count(), 0)

    def test_invoice_signoff_page_and_pdfs_name_the_jobs_own_shop(self):
        """Another shop's customer signs its invoice and keeps its PDFs: that shop's name, phone and clock,
        never Imperial's, and the signature and total are kept as signed."""
        from app.invoice_signoff import InvoiceSignoff
        from app.models import Invoice, Payment
        self.move_shop_east()
        order_id = self.add_shop_job()
        with self.Session() as db, tenancy.all_shops():
            line = db.query(LineItem).one()
            line.approval = "approved"
            inv = Invoice(repair_order_id=order_id, subtotal=100.0, tax_rate=0.0, tax_amount=0.0, total=100.0,
                          status="sent", shop_id=2)
            db.add(inv)
            db.flush()
            db.add(InvoiceSignoff(invoice_id=inv.id, reference="D-7", created_by="desertfix",
                                  statements="The work listed was done.\nI owe the balance shown."))
            db.commit()
            iid = inv.id
        url = f"/sign/invoice/{iid}?token=desert-private-link-0001"
        signature = "data:image/png;base64," + "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        with self.env(), patch.object(socket.socket, "connect", no_network):
            client = TestClient(app, follow_redirects=False)
            page = client.get(url)
            self.assertEqual(page.status_code, 200, page.text[:300])
            self.assertIn("Invoice D-7 · Desert Mobile Fix", page.text)
            self.assertIn("(602) 555-0199", page.text)
            for imperial in ("Imperial Auto Care", "(480) 914-4144", "Glendale"):
                self.assertNotIn(imperial, page.text)
            done = client.post(url, data={"signature_data": signature, "approved_by": "Testy Sampleton", "agree": "yes"})
            self.assertEqual(done.status_code, 303, done.text[:300])
            pdf = client.get(f"/sign/invoice/{iid}/signed.pdf?token=desert-private-link-0001")
            self.assertEqual(pdf.status_code, 200)
            self.assertIn("Desert_Mobile_Fix_Signed_", pdf.headers["content-disposition"])
            self.assertIn(b"Desert Mobile Fix", pdf.content)
            self.assertIn(b"Eastern time", pdf.content)
            self.assertNotIn(b"Imperial", pdf.content)
            self.assertNotIn(b"Arizona", pdf.content)
            with self.Session() as db, tenancy.all_shops():
                db.add(Payment(invoice_id=iid, amount=100.0, method="zelle", reference="made-up", shop_id=2))
                db.get(Invoice, iid).status = "paid"
                db.commit()
            receipt = client.get(f"/sign/invoice/{iid}/receipt.pdf?token=desert-private-link-0001")
            self.assertEqual(receipt.status_code, 200)
            self.assertIn("Desert_Mobile_Fix_Receipt_", receipt.headers["content-disposition"])
            self.assertIn(b"PAID IN FULL", receipt.content)
            self.assertNotIn(b"Imperial", receipt.content)
        with self.Session() as db, tenancy.all_shops():
            signed = db.query(InvoiceSignoff).one()
            self.assertEqual(signed.signed_name, "Testy Sampleton")
            self.assertEqual(signed.signed_total, 100.0)
            self.assertEqual(db.query(Communication).count(), 0)

    def test_imperials_own_status_link_is_unchanged(self):
        self.add_shop_job(shop_id=1, token="imperial-private-link-0001")
        with self.env():
            page = TestClient(app, follow_redirects=False).get("/status/imperial-private-link-0001")
            self.assertEqual(page.status_code, 200)
            self.assertIn("Imperial Auto Care", page.text)
            self.assertIn("(480) 914-4144", page.text)
            self.assertIn("(Arizona time)", page.text)


    def setup_form(self, **extra):
        form = {"name": "Desert Mobile Fix", "kind": "mobile", "timezone": "America/Phoenix", "phone": "6025550199",
                "tax_percent": "8.6", "open_0": "on", "opens_0": "08:00", "closes_0": "17:00",
                "minutes_brake-pads-rotors": "120", "brake_sedan": "189", "brake_suv": "209", "brake_pickup": "239",
                "mobile_brake-pads-rotors": "on", "terms_on": "on",
                "terms_text": "Made-up terms: storage after 3 days.\n\nDeposits are not refundable once parts are ordered."}
        for key in __import__("app.pricing", fromlist=["RATE_LABELS"]).RATE_LABELS:
            form[f"rate_{key}"] = "120"
        return {**form, **extra}

    def test_owner_sets_brake_package_prices_and_approval_terms(self):
        from app.public_site import bookable_service
        with self.env():
            client = TestClient(app, follow_redirects=False)
            client.post("/login", data={"username": "desertfix", "password": PASSWORD})
            page = client.get("/shop/setup")
            self.assertIn("Approval page terms", page.text)
            self.assertIn('name="brake_suv"', page.text)
            self.assertEqual(client.post("/shop/setup", data=self.setup_form(brake_suv="")).headers["location"],
                             "/shop/setup?error=brakes")
            self.assertEqual(client.post("/shop/setup", data=self.setup_form(terms_text="  ")).headers["location"],
                             "/shop/setup?error=terms")
            self.assertEqual(client.post("/shop/setup", data=self.setup_form()).headers["location"], "/shop/setup?saved=1")
            self.assertIn("Deposits are not refundable", client.get("/shop/setup").text)
        business_settings.clear_cache()
        shop_settings.clear_cache()
        with self.env(), tenancy.use_shop(2):
            brakes = bookable_service("brake-pads-rotors")
            self.assertEqual([t[2] for t in brakes.tiers], [189.0, 209.0, 239.0])
            self.assertEqual((brakes.price_label, brakes.mobile), ("From $189 per axle", True))
            self.assertEqual(public_routes.package_price(brakes, "suv", 2), 418.0)
            self.assertIn("storage after 3 days", shop_settings.approval_terms(2))
        with self.env(), tenancy.use_shop(1):
            self.assertIsNone(bookable_service("brake-pads-rotors"))  # Imperial's own prices are untouched
            self.assertNotIn("storage after 3 days", shop_settings.approval_terms(1))
        with self.env():  # leaving all three blank takes requests instead of bookings
            client = TestClient(app, follow_redirects=False)
            client.post("/login", data={"username": "desertfix", "password": PASSWORD})
            client.post("/shop/setup", data=self.setup_form(brake_sedan="", brake_suv="", brake_pickup="", terms_on=""))
        business_settings.clear_cache()
        shop_settings.clear_cache()
        with self.env(), tenancy.use_shop(2):
            self.assertIsNone(bookable_service("brake-pads-rotors"))
            self.assertEqual(shop_settings.approval_terms(2), "")

    def test_signing_link_asks_for_the_shops_own_terms(self):
        self.add_shop_job()
        terms = {"on": True, "text": "Made-up terms: storage after 3 days.\n\nPickup within a week."}
        with self.Session() as db, tenancy.all_shops():
            shop = db.get(Shop, 2)
            values = json.loads(shop.settings_json)
            values["approval_terms"] = json.dumps(terms)
            shop.settings_json = json.dumps(values)
            db.commit()
        shop_settings.clear_cache()
        with self.env(), patch.object(socket.socket, "connect", no_network):
            client = TestClient(app, follow_redirects=False)
            page = client.get("/sign/ro/desert-private-link-0001")
            self.assertIn("Made-up terms: storage after 3 days.", page.text)
            self.assertIn("Pickup within a week.", page.text)
            with self.Session() as db, tenancy.all_shops():
                line = db.query(LineItem).one()
            signed = {f"line_{line.id}": "approved", "approved_by": "Testy Sampleton", "signature_data": "data:image/png;base64,AAAA"}
            refused = client.post("/sign/ro/desert-private-link-0001", data=signed)
            self.assertEqual(refused.status_code, 422)
            self.assertIn("agree to the shop terms", refused.text)
            done = client.post("/sign/ro/desert-private-link-0001", data={**signed, "terms_ok": "on"})
            self.assertEqual(done.status_code, 200, done.text[:300])
        with self.Session() as db, tenancy.all_shops():
            order = db.query(RepairOrder).one()
            self.assertIn("Customer agreed to the shop terms (version", order.tech_notes)
            self.assertEqual(db.query(LineItem).one().approval, "approved")


if __name__ == "__main__":
    unittest.main()
