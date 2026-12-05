"""Each shop's own rates, tax and hours, and shop sign-up. Made-up data, private database, nothing is sent."""
import json
import os
import unittest
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import business_settings, pricing, shop_settings, tenancy
from app.auth import hash_password
from app.business_settings import BusinessSetting, BusinessSettingChange
from app.database import Base, get_db
from app.main import app
from app.models import LineItem, User
from app.routes import shop_signup
from app.routes.invoices import totals_for
from app.shop_model import Shop

PASSWORD = "fixture-password-1"
SIGNUP = {"name": "Desert Mobile Fix", "kind": "mobile", "phone": "6025550199", "timezone": "America/Phoenix",
          "owner_name": "Test Owner", "username": "desertfix", "password": PASSWORD, "password_again": PASSWORD,
          "shop_rate": "120", "mobile_rate": "140", "tax_percent": "8.6", "track_arrivals": "on"}


class ShopSettingsTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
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
        shop_signup._recent.clear()
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            db.commit()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        business_settings.clear_cache()
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def env(self, signup=True):
        values = {"MULTI_SHOP_ENABLED": "true"}
        if signup:
            values["SHOP_SIGNUP_ENABLED"] = "true"
        return patch.dict(os.environ, values)

    def client(self):
        return TestClient(app, follow_redirects=False)

    def sign_up(self, **changes):
        client = self.client()
        return client, client.post("/start-shop", data={**SIGNUP, **changes})

    def test_sign_up_is_closed_unless_both_switches_are_on(self):
        client = self.client()
        self.assertEqual(client.get("/start-shop").status_code, 404)
        with self.env(signup=False):
            self.assertEqual(client.get("/start-shop").status_code, 404)
            self.assertEqual(client.post("/start-shop", data=SIGNUP).status_code, 404)
        with patch.dict(os.environ, {"SHOP_SIGNUP_ENABLED": "true"}):
            self.assertEqual(client.get("/start-shop").status_code, 404)
        with self.Session() as db:
            self.assertEqual(db.query(Shop).count(), 1)

    def test_sign_up_makes_a_test_shop_with_its_owner_rates_tax_and_hours_and_signs_in(self):
        with self.env():
            self.assertEqual(self.client().get("/start-shop").status_code, 200)
            client, response = self.sign_up()
            self.assertEqual(response.headers["location"], "/shop/setup?welcome=1")
            with self.Session() as db, tenancy.all_shops():
                shop = db.query(Shop).filter(Shop.slug == "desert-mobile-fix").one()
                owner = db.query(User).filter(User.username == "desertfix").one()
                saved = json.loads(shop.settings_json)
            self.assertTrue(shop.is_test)
            self.assertEqual((shop.kind, shop.timezone, shop.track_arrivals), ("mobile", "America/Phoenix", True))
            self.assertEqual((owner.shop_id, owner.role, owner.must_change_password), (shop.id, "owner", False))
            self.assertEqual(json.loads(saved["labor_rates"]), {"shop": 120.0, "mobile": 140.0, "diesel": 120.0, "cspr": 120.0, "service_call": 0.0})
            self.assertEqual(float(saved["tax_rate"]), 0.086)
            self.assertEqual(json.loads(saved["shop_hours"])["0"], ["08:00", "17:00"])
            page = client.get("/shop/setup?welcome=1")
            self.assertEqual(page.status_code, 200)
            self.assertIn("Desert Mobile Fix", page.text)
            self.assertIn('value="8.6"', page.text)
            self.assertIn('value="120"', page.text)

    def test_sign_up_refuses_bad_input_and_saves_nothing(self):
        with self.env():
            cases = {"tax": {"tax_percent": "25"}, "rate": {"shop_rate": "abc"}, "match": {"password_again": "something-else-12"},
                     "password": {"password": "short", "password_again": "short"}, "kind": {"kind": "boat"},
                     "username": {"username": "x"}, "busy": {"website": "http://spam.example"}}
            for error, change in cases.items():
                _, response = self.sign_up(**change)
                self.assertEqual(response.headers["location"], f"/start-shop?error={error}", error)
            _, response = self.sign_up(username="owner")
            self.assertEqual(response.headers["location"], "/start-shop?error=taken")
            with self.Session() as db:
                self.assertEqual(db.query(Shop).count(), 1)

    def test_sign_ups_are_limited_per_address(self):
        with self.env():
            for i in range(shop_signup.SIGNUPS_PER_HOUR):
                _, response = self.sign_up(name=f"Shop {i}", username=f"shopowner{i}")
                self.assertEqual(response.headers["location"], "/shop/setup?welcome=1")
            _, response = self.sign_up(name="One too many", username="toomany")
            self.assertEqual(response.headers["location"], "/start-shop?error=busy")

    def test_another_shop_uses_its_own_rates_tax_and_hours_never_imperials(self):
        with self.Session() as db:
            db.add(BusinessSetting(key="labor_rates", value=json.dumps({"shop": 155}), updated_by="t", updated_at=_now()))
            db.add(BusinessSetting(key="google_review_link", value="https://example.com/imperial-review", updated_by="t", updated_at=_now()))
            db.commit()
        with self.env():
            self.sign_up()
            with self.Session() as db, tenancy.all_shops():
                shop_id = db.query(Shop).filter(Shop.slug == "desert-mobile-fix").one().id
            business_settings.clear_cache()
            self.assertEqual(pricing.rates()["shop"], 155.0)  # no shop set: Imperial
            self.assertEqual(shop_settings.tax_rate(), 0.092)
            with tenancy.use_shop(shop_id):
                self.assertEqual(pricing.rates()["shop"], 120.0)
                self.assertEqual(pricing.rates()["mobile"], 140.0)
                self.assertEqual(pricing.rates()["diesel"], 120.0)  # its own shop rate, not Imperial's
                self.assertEqual(pricing.rates()["service_call"], 0.0)
                self.assertEqual(shop_settings.tax_rate(), 0.086)
                self.assertIsNone(business_settings.raw("google_review_link"))
                self.assertIsNotNone(business_settings.raw("shop_hours"))
            self.assertEqual(shop_settings.tax_rate(shop_id), 0.086)
            self.assertEqual(shop_settings.tax_rate(1), 0.092)
            part = LineItem(item_type="part", description="Made-up part", quantity=1, unit_price=100, shop_id=shop_id)
            self.assertEqual(totals_for([part]), (100.0, 0.086, 8.6, 108.6))
            imperial_part = LineItem(item_type="part", description="Made-up part", quantity=1, unit_price=100, shop_id=1)
            self.assertEqual(totals_for([imperial_part]), (100.0, 0.092, 9.2, 109.2))

    def test_switched_off_imperial_is_unchanged_whatever_a_shop_saved(self):
        with self.env():
            self.sign_up()
            with self.Session() as db, tenancy.all_shops():
                shop_id = db.query(Shop).filter(Shop.slug == "desert-mobile-fix").one().id
        business_settings.clear_cache()
        with tenancy.use_shop(shop_id):
            self.assertEqual(shop_settings.tax_rate(), 0.092)
            self.assertEqual(pricing.rates()["shop"], pricing.DEFAULT_RATES["shop"])
        part = LineItem(item_type="part", description="Made-up part", quantity=1, unit_price=100, shop_id=shop_id)
        self.assertEqual(totals_for([part])[1], 0.092)

    def test_shop_owner_saves_setup_and_the_change_is_logged_under_their_shop(self):
        with self.env():
            client, _ = self.sign_up()
            form = {"name": "Desert Mobile Fix LLC", "kind": "both", "phone": "6025550198", "timezone": "America/Denver",
                    "rate_shop": "125", "rate_mobile": "145", "rate_diesel": "160", "rate_cspr": "145", "rate_service_call": "60",
                    "tax_percent": "9.1", "open_0": "on", "opens_0": "07:00", "closes_0": "15:00",
                    "open_5": "on", "opens_5": "09:00", "closes_5": "13:00"}
            response = client.post("/shop/setup", data=form)
            self.assertEqual(response.headers["location"], "/shop/setup?saved=1")
            with self.Session() as db, tenancy.all_shops():
                shop = db.query(Shop).filter(Shop.slug == "desert-mobile-fix").one()
                saved = json.loads(shop.settings_json)
                changes = {c.key for c in db.query(BusinessSettingChange).all()}
                imperial_rows = db.query(BusinessSetting).count()
            self.assertEqual((shop.name, shop.kind, shop.timezone), ("Desert Mobile Fix LLC", "both", "America/Denver"))
            self.assertEqual(json.loads(saved["labor_rates"])["diesel"], 160.0)
            self.assertEqual(float(saved["tax_rate"]), 0.091)
            self.assertEqual(json.loads(saved["shop_hours"]), {"0": ["07:00", "15:00"], "5": ["09:00", "13:00"]})
            self.assertEqual(changes, {f"shop{shop.id}:labor_rates", f"shop{shop.id}:tax_rate", f"shop{shop.id}:shop_hours"})
            self.assertEqual(imperial_rows, 0)
            bad = client.post("/shop/setup", data={**form, "opens_0": "16:00"})
            self.assertEqual(bad.headers["location"], "/shop/setup?error=hours")
            bad = client.post("/shop/setup", data={**form, "tax_percent": "-1"})
            self.assertEqual(bad.headers["location"], "/shop/setup?error=tax")

    def test_imperials_owner_keeps_business_settings_and_staff_cannot_open_setup(self):
        with self.env():
            owner = self.client()
            owner.post("/login", data={"username": "owner", "password": PASSWORD})
            response = owner.get("/shop/setup")
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/settings/business")
            client, _ = self.sign_up()
            with self.Session() as db, tenancy.all_shops():
                shop_id = db.query(Shop).filter(Shop.slug == "desert-mobile-fix").one().id
                db.add(User(username="desertech", password_hash=hash_password(PASSWORD), role="tech", shop_id=shop_id))
                db.commit()
            tech = self.client()
            tech.post("/login", data={"username": "desertech", "password": PASSWORD})
            self.assertEqual(tech.get("/shop/setup").status_code, 403)
            self.assertIn("/shop/setup", client.get("/settings").text)


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


if __name__ == "__main__":
    unittest.main()
