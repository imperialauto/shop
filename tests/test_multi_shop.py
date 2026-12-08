"""Multi-shop version: each shop sees only its own records. Made-up data, private database, nothing is sent."""
import os
import unittest
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import tenancy
from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Customer, RepairOrder, User, Vehicle
from app.shop_model import Shop

PASSWORD = "fixture-password-1"
NEW_PASSWORD = "fixture-password-2"


class MultiShopTests(unittest.TestCase):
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
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            imperial = Customer(first_name="Imperialonly", last_name="Customer", phone="6025550101")
            db.add(imperial)
            db.flush()
            car = Vehicle(customer_id=imperial.id, year=2016, make="Ford", model="Focus")
            db.add(car)
            db.flush()
            db.add(RepairOrder(customer_id=imperial.id, vehicle_id=car.id, concern="Imperial job"))
            db.commit()
            self.imperial_customer = imperial.id
            self.imperial_job = db.query(RepairOrder).one().id

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def on(self):
        return patch.dict(os.environ, {"MULTI_SHOP_ENABLED": "true"})

    def sign_in(self, name="owner", password=PASSWORD):
        client = TestClient(app, follow_redirects=False)
        client.post("/login", data={"username": name, "password": password})
        return client

    def add_test_shop(self, owner):
        return owner.post("/settings/shops", data={"name": "Test Mobile Mechanic", "kind": "mobile", "track_arrivals": "on",
                                                  "owner_name": "Test Owner", "username": "testshop", "password": PASSWORD})

    def second_shop_owner(self):
        client = self.sign_in("testshop")
        client.post("/settings/change-password", data={"current_password": PASSWORD, "new_password": NEW_PASSWORD})
        return client

    def test_a_fresh_database_starts_with_imperial_as_shop_1_and_old_records_belong_to_it(self):
        with self.Session() as db:
            self.assertEqual([(s.id, s.name) for s in db.query(Shop).all()], [(1, "Imperial Auto Care")])
            self.assertEqual({c.shop_id for c in db.query(Customer).all()}, {1})
            self.assertEqual(db.get(User, 1).shop_id, 1)

    def test_switched_off_nothing_is_filtered_and_the_shops_page_is_hidden(self):
        with self.Session() as db:
            db.add(Shop(id=2, slug="other", name="Other"))
            db.add(Customer(first_name="Othershop", last_name="Customer", shop_id=2))
            db.commit()
        owner = self.sign_in()
        with patch.dict(os.environ, {"MULTI_SHOP_ENABLED": ""}):
            self.assertIn("Othershop", owner.get("/customers/").text)
            self.assertEqual(owner.get("/settings/shops").status_code, 404)
            self.assertNotIn('href="/settings/shops"', owner.get("/settings").text)

    def test_imperial_owner_adds_a_test_shop_with_its_first_owner_login(self):
        with self.on():
            owner = self.sign_in()
            self.assertIn('href="/settings/shops"', owner.get("/settings").text)
            self.assertEqual(self.add_test_shop(owner).headers["location"], "/settings/shops?saved=1")
            page = owner.get("/settings/shops").text
            self.assertIn("Test Mobile Mechanic", page)
            self.assertIn("Mobile only", page)
            self.assertIn("leave and arrival times", page)
            self.assertEqual(self.add_test_shop(owner).headers["location"], "/settings/shops?error=taken")
        with self.Session() as db:
            shop = db.query(Shop).filter(Shop.slug == "test-mobile-mechanic").one()
            self.assertTrue(shop.is_test and shop.track_arrivals)
            login = db.query(User).filter(User.username == "testshop").one()
            self.assertEqual((login.shop_id, login.role, login.must_change_password), (shop.id, "owner", True))

    def test_a_second_shop_never_sees_imperials_records(self):
        with self.on():
            self.add_test_shop(self.sign_in())
            other = self.second_shop_owner()
            customers = other.get("/customers/")
            self.assertEqual(customers.status_code, 200)
            self.assertNotIn("Imperialonly", customers.text)
            self.assertEqual(other.get(f"/customers/{self.imperial_customer}").status_code, 404)
            self.assertEqual(other.get(f"/ro/{self.imperial_job}").status_code, 404)
            self.assertNotIn("Imperial job", other.get("/ro/").text)
            self.assertEqual(other.get("/settings/shops").status_code, 403)

    def test_another_shop_cannot_open_imperials_own_pages_or_see_them_in_the_menu(self):
        with self.on():
            self.add_test_shop(self.sign_in())
            other = self.second_shop_owner()
            for path in ("/changes", "/alerts", "/finance/", "/finance/costs", "/notifications", "/questions",
                         "/suggestions", "/mail", "/uhaul", "/settings/security-privacy", "/settings/phone-times",
                         "/developer", "/developer/health", "/developer/access"):
                self.assertEqual(other.get(path).status_code, 403, path)
            self.assertEqual(other.post("/board/todos", data={"title": "Not ours"}).status_code, 403)
            home = other.get("/dashboard")
            self.assertEqual(home.status_code, 200)
            for link in ('href="/changes"', 'href="/developer"', 'href="/alerts"', 'href="/finance/"', 'href="/notifications"', "Report a problem"):
                self.assertNotIn(link, home.text, link)
            self.assertNotIn("Imperial Auto Care<small>", home.text)
            self.assertNotIn("Imperial Auto Care", home.text.split("</title>")[0])
            owner = self.sign_in()  # Imperial's own owner still has everything
            self.assertEqual(owner.get("/changes").status_code, 200)
            self.assertIn('href="/developer"', owner.get("/dashboard").text)

    def test_another_shops_office_has_no_ask_jae_box_and_cannot_send_him_a_question(self):
        # "Ask Jae" sends Imperial's owner a phone alert; another shop's office must not reach him.
        with self.on():
            self.add_test_shop(self.sign_in())
            with self.Session() as db:
                shop_id = db.query(Shop).filter(Shop.id != 1).one().id
                db.add(User(id=50, username="otheroffice", password_hash=hash_password(PASSWORD), role="office",
                            shop_id=shop_id))
                theirs = Customer(first_name="Theirs", last_name="Customer", phone="6025550199", shop_id=shop_id)
                db.add(theirs)
                db.commit()
                theirs_id = theirs.id
            office = self.sign_in("otheroffice")
            office.post("/settings/change-password", data={"current_password": PASSWORD, "new_password": NEW_PASSWORD})
            page = office.get(f"/customers/{theirs_id}")
            self.assertEqual(page.status_code, 200)
            self.assertNotIn('id="ask-owner"', page.text)
            self.assertEqual(office.post("/questions/ask", data={"question": "Can I give a discount?",
                                                                  "back": f"/customers/{theirs_id}"}).status_code, 403)

    def test_another_shop_never_texts_from_imperials_line_and_its_pos_carry_no_imperial_letters(self):
        import asyncio
        from app import po_numbers
        from app.routes import webhooks
        with self.on(), patch.object(webhooks, "OPENPHONE_API_KEY", "made-up-key"), \
                patch.object(webhooks, "sending_allowed", return_value=True), \
                patch.object(webhooks, "get_phone_number_id", side_effect=AssertionError("must not reach Quo")):
            with tenancy.use_shop(2):
                self.assertEqual(asyncio.run(webhooks.send_sms("6025550101", "hi")), {"error": "no line for this shop"})
                self.assertEqual(po_numbers.for_job(21), "PO-0021")
                self.assertEqual(po_numbers.find_in_text("Customer PO: PO-0021 Invoice 88"), [21])
            self.assertEqual(po_numbers.for_job(21), "IAC-0021")
            self.assertEqual(po_numbers.find_in_text("PO-0021"), [])

    def test_another_shops_ask_for_approval_makes_the_link_to_send_and_never_touches_imperials_line(self):
        from app import customer_file
        from app.models import LineItem
        with self.on():
            self.add_test_shop(self.sign_in())
            other = self.second_shop_owner()
            with tenancy.all_shops(), self.Session() as db:
                shop_id = db.query(User).filter(User.username == "testshop").one().shop_id
            with tenancy.use_shop(shop_id), self.Session() as db:
                buyer = Customer(first_name="Linkonly", last_name="Customer", phone="(602) 555-0123")
                db.add(buyer)
                db.flush()
                car = Vehicle(customer_id=buyer.id, year=2018, make="Honda", model="CR-V")
                db.add(car)
                db.flush()
                ro = RepairOrder(customer_id=buyer.id, vehicle_id=car.id, concern="Brakes")
                db.add(ro)
                db.flush()
                db.add(LineItem(repair_order_id=ro.id, description="Front brakes", unit_price=195, item_type="labor"))
                db.commit()
                ro_id = ro.id
            with patch.object(customer_file.httpx, "get", side_effect=AssertionError("read Imperial's shop line")):
                page = other.get(f"/ro/{ro_id}").text
                self.assertNotIn("their approval link now", page)
                self.assertNotIn("Offer Snap Finance", page)
                asked = other.post(f"/ro/{ro_id}/request-approval")
                self.assertIn("link=copy", asked.headers["location"])
                shown = other.get(f"/ro/{ro_id}?link=copy").text
                self.assertIn("Nothing was texted", shown)
            with tenancy.use_shop(shop_id), self.Session() as db:
                ro = db.get(RepairOrder, ro_id)
                self.assertEqual([li.approval for li in ro.line_items], ["pending"])
                self.assertIn(ro.public_token, shown)

    def test_new_records_belong_to_the_shop_that_made_them_even_with_the_same_phone(self):
        with self.on():
            owner = self.sign_in()
            self.add_test_shop(owner)
            other = self.second_shop_owner()
            made = other.post("/customers/new", data={"first_name": "Secondshop", "last_name": "Customer",
                                                      "phone": "(602) 555-0101", "then": "customer"})
            self.assertEqual(made.status_code, 303)
            self.assertNotIn("existing=1", made.headers["location"], "matched Imperial's customer by phone")
            self.assertNotIn("Secondshop", owner.get("/customers/").text)
            self.assertIn("Imperialonly", owner.get("/customers/").text)
        with self.Session() as db:
            made = db.query(Customer).filter(Customer.first_name == "Secondshop").one()
            self.assertNotEqual(made.shop_id, 1)

    def test_another_shop_cannot_text_a_tech_a_job_link_from_imperials_line(self):
        from app import tech_links
        from app.dispatch_model import DispatchOutbound
        tech_links._ready.clear()
        with self.on():
            self.add_test_shop(self.sign_in())
            with tenancy.all_shops(), self.Session() as db:
                shop_id = db.query(User).filter(User.username == "testshop").one().shop_id
            with tenancy.use_shop(shop_id), self.Session() as db:
                tech = tech_links.add_tech(db, "Sam Wrench", "(602) 555-0177", "", "testshop")
                buyer = Customer(first_name="Otherjob", last_name="Customer", phone="(602) 555-0124")
                db.add(buyer)
                db.flush()
                car = Vehicle(customer_id=buyer.id, year=2015, make="Chevy", model="Silverado")
                db.add(car)
                db.flush()
                ro = RepairOrder(customer_id=buyer.id, vehicle_id=car.id, concern="No start", assigned_tech_id=tech.id)
                db.add(ro)
                db.commit()
                self.assertNotEqual(ro.shop_id, 1)
                self.assertTrue(tech.username.startswith("tech-sam-wrench-"))
                self.assertIn("text line", tech_links.why_not(db, ro, tech))
                with self.assertRaises(ValueError):
                    tech_links.queue_text(db, ro, tech, "testshop")
                db.rollback()
            with tenancy.all_shops(), self.Session() as db:
                self.assertEqual(db.query(DispatchOutbound).count(), 0, "a text was queued on Imperial's line")
                self.assertEqual(db.query(tech_links.TechJobLink).count(), 0)

    def test_user_names_are_unique_across_shops(self):
        with self.on():
            self.add_test_shop(self.sign_in())
            other = self.second_shop_owner()
            taken = other.post("/settings/users/create", data={"username": "owner", "password": PASSWORD, "role": "tech"})
            self.assertEqual(taken.headers["location"], "/settings?user_error=taken#team")

    def test_the_orm_filter_covers_lookups_by_id_and_bulk_changes(self):
        with self.Session() as db:
            db.add(Shop(id=2, slug="other", name="Other"))
            db.commit()
        with self.on(), tenancy.use_shop(2), self.Session() as db:
            self.assertIsNone(db.get(Customer, self.imperial_customer))
            self.assertEqual(db.query(Customer).count(), 0)
            db.query(Customer).update({"notes": "changed by another shop"})
            db.commit()
            db.add(Customer(first_name="Stamped", last_name="Record"))
            db.commit()
        with self.Session() as db:
            self.assertIsNone(db.get(Customer, self.imperial_customer).notes)
            self.assertEqual(db.query(Customer).filter(Customer.first_name == "Stamped").one().shop_id, 2)


if __name__ == "__main__":
    unittest.main()
