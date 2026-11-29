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

from app import business_settings, canned_jobs, instant_quote, launch_offer, shop_settings, tenancy
from app.auth import hash_password
from app.database import Base, get_db
from app.dispatch_model import DispatchItem
from app.lead_model import ServiceLead
from app.main import app
from app.models import Communication, RepairOrder, User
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
            for imperial in ("Imperial Auto Care", "(480) 914-4144", "Glendale", "application/ld+json", "Launch offer"):
                self.assertNotIn(imperial, home.text)
            contact = client.get("/site/contact")
            self.assertEqual(contact.status_code, 200)
            self.assertNotIn("Imperial Auto Care", contact.text)
            for path in ("/site/services", "/site/pricing", "/site/faq", "/site/our-work", "/site/roadside"):
                self.assertEqual(client.get(path).status_code, 303, path)
            self.assertEqual(client.get("/site/book").status_code, 200)
            # Back to Imperial's site from the same browser.
            client.get("/s/imperial")
            self.assertIn("Imperial Auto Care", client.get("/site/").text)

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
            self.assertEqual(canned_jobs.packages(), [])
            self.assertEqual(public_routes.calendar_busy(__import__("datetime").datetime.now()), [])
        with self.env(INSTANT_QUOTES_ENABLED="true"), tenancy.use_shop(1):
            self.assertTrue(instant_quote.jobs())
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


if __name__ == "__main__":
    unittest.main()
