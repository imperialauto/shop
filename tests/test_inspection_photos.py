"""Photos on each inspection item ("Brakes · Needs attention"). Synthetic data, private database."""
import json
import unittest

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Customer, LineItem, RepairOrder, RoAttachment, User, Vehicle

PASSWORD = "fixture-password-1"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class InspectionPhotoTests(unittest.TestCase):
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
            for uid, name, role in ((1, "owner", "owner"), (2, "crew", "tech")):
                db.add(User(id=uid, username=name, password_hash=hash_password(PASSWORD), role=role))
            customer = Customer(first_name="Test", last_name="Driver", phone="+16025550199")
            vehicle = Vehicle(customer=customer, year=2012, make="Ford", model="Fusion")
            ro = RepairOrder(id=8, customer=customer, vehicle=vehicle, status="in_progress", concern="x",
                             public_token="synthetic-8")
            other = RepairOrder(id=9, customer=customer, vehicle=vehicle, status="in_progress", concern="y",
                                public_token="synthetic-9")
            db.add_all([customer, vehicle, ro, other])
            db.add(LineItem(id=1, repair_order=ro, description="Front pads", approval="pending", quantity=1, unit_price=200))
            db.commit()
        self.owner, self.tech = self.login("owner"), self.login("crew")
        self.public = TestClient(app, follow_redirects=False)

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def login(self, username):
        client = TestClient(app, follow_redirects=False)
        client.post("/login", data={"username": username, "password": PASSWORD})
        return client

    def save_inspection(self, **form):
        return self.owner.post("/ro/8/inspection", data=form)

    def area_upload(self, client, area, files=(("a.jpg", JPEG, "image/jpeg"),), json_reply=True, **form):
        headers = {"Accept": "application/json"} if json_reply else {}
        return client.post("/ro/8/attachments", files=[("files", f) for f in files],
                           data={"inspection_area": area, **form}, headers=headers)

    def areas(self):
        with self.Session() as db:
            return {a.id: (a.inspection_area, a.line_item_id, a.visibility) for a in db.query(RoAttachment)}

    def test_photo_button_on_an_item_saves_it_under_that_item_and_answers_in_place(self):
        got = self.area_upload(self.owner, "Brakes", visibility="customer")
        self.assertEqual(got.status_code, 200)
        out = got.json()
        self.assertEqual(len(out["saved"]), 1)
        self.assertEqual(out["saved"][0]["url"], "/ro/8/attachments/1")
        self.assertEqual(self.areas(), {1: ("Brakes", None, "customer")})

    def test_without_script_the_upload_returns_to_the_item(self):
        got = self.area_upload(self.owner, "Brakes", json_reply=False)
        self.assertEqual(got.status_code, 303)
        self.assertTrue(got.headers["location"].endswith("#area-brakes"))

    def test_tech_photos_on_an_item_stay_shop_only(self):
        self.area_upload(self.tech, "Brakes", visibility="customer")
        self.assertEqual(self.areas()[1][2], "internal")

    def test_unknown_area_is_refused_and_saves_nothing(self):
        self.assertEqual(self.area_upload(self.owner, "Glovebox snacks").status_code, 422)
        self.assertEqual(self.areas(), {})

    def test_other_area_saved_on_the_job_can_take_photos(self):
        self.save_inspection(extra_area="Trailer hitch", extra_cond="watch")
        self.assertEqual(self.area_upload(self.owner, "Trailer hitch").status_code, 200)
        self.assertEqual(self.areas()[1][0], "Trailer hitch")

    def test_item_on_the_vehicles_own_checklist_can_take_photos(self):
        self.assertEqual(self.area_upload(self.owner, "Parking brake").status_code, 422)  # not on a Fusion's list
        with self.Session() as db:
            van = Vehicle(customer_id=db.get(RepairOrder, 8).customer_id, year=2019, make="Mercedes-Benz",
                          model="Sprinter 2500")
            db.add(van)
            db.get(RepairOrder, 8).vehicle = van
            db.commit()
        got = self.area_upload(self.owner, "Parking brake")
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual([a for a, _, _ in self.areas().values()], ["Parking brake"])

    def test_job_page_shows_photos_next_to_the_item(self):
        self.save_inspection(cond_1="now", note_1="Pads at 2 mm")
        self.area_upload(self.owner, "Brakes", visibility="customer")
        page = self.owner.get("/ro/8").text
        row = page.index('id="area-brakes"')
        self.assertIn("/ro/8/attachments/1", page[row:row + 1500])
        self.assertIn('data-area-photo="Brakes"', page)
        self.assertIn('value="area:Brakes"', page)  # also pickable from Photos & files

    def test_photos_card_redraws_after_an_item_upload(self):
        # Dec 5: Photos & files kept saying "No photos on this job yet" after + Photo until a reload.
        page = self.owner.get("/ro/8").text
        self.assertIn("refreshPhotosCard()", page)
        self.assertEqual(page.count('id="evidence"'), 1)  # the card the page swaps in place
        self.area_upload(self.owner, "Brakes", visibility="customer")
        fresh = self.owner.get("/ro/8").text  # what the redraw fetches
        card = fresh[fresh.index('id="evidence"'):]
        self.assertIn('id="file-1"', card)
        self.assertIn("Brakes · owner", card)
        self.assertIn("/ro/8/attachments/1/place", card)
        self.assertIn("Hide from customer", card)
        self.assertNotIn("No photos on this job yet", card)

    def test_photos_follow_the_item_when_the_checklist_is_saved_again(self):
        self.save_inspection(cond_1="now")
        self.area_upload(self.owner, "Brakes", visibility="customer")
        self.save_inspection(cond_1="watch", note_1="changed")  # saving replaces checklist rows
        self.assertEqual(self.areas()[1][0], "Brakes")
        status = self.public.get("/status/synthetic-8").text
        brakes = status.index("Brakes · ")
        self.assertIn("/status/synthetic-8/files/1", status[brakes:brakes + 1500])

    def test_customer_sees_item_photos_next_to_the_item_and_the_rest_in_the_gallery(self):
        self.save_inspection(cond_1="now", note_1="Pads at 2 mm")
        self.area_upload(self.owner, "Brakes", visibility="customer")                         # 1: under Brakes
        self.owner.post("/ro/8/attachments", files=[("files", ("b.png", PNG, "image/png"))],
                        data={"visibility": "customer"})                                      # 2: whole job
        self.area_upload(self.owner, "Exhaust", visibility="customer")                        # 3: area not checked
        self.area_upload(self.owner, "Brakes")                                                # 4: shop only
        status = self.public.get("/status/synthetic-8").text
        brakes = status.index("Brakes · ")
        item = status[brakes:status.index("</li>", brakes)]
        self.assertIn("/status/synthetic-8/files/1", item)
        self.assertNotIn("/status/synthetic-8/files/2", item)
        start = status.index("More photos from the shop")
        # The gallery sits above the checklist on the plain page and below it on the customer link page.
        gallery = status[start:brakes] if start < brakes else status[start:]
        self.assertIn("/status/synthetic-8/files/2", gallery)
        self.assertIn("/status/synthetic-8/files/3", gallery)  # Exhaust isn't on the checklist, so nothing hides
        self.assertNotIn("/status/synthetic-8/files/1", gallery)
        self.assertNotIn("/status/synthetic-8/files/4", status)

    def test_old_photos_can_be_moved_onto_an_item_and_back(self):
        self.owner.post("/ro/8/attachments", files=[("files", ("b.png", PNG, "image/png"))], data={"visibility": "customer"})
        got = self.owner.post("/ro/8/attachments/1/place", data={"place": "area:Brakes"})
        self.assertEqual(got.status_code, 303)
        self.assertEqual(self.areas()[1], ("Brakes", None, "customer"))
        self.owner.post("/ro/8/attachments/1/place", data={"place": "line:1"})
        self.assertEqual(self.areas()[1][:2], (None, 1))
        self.owner.post("/ro/8/attachments/1/place", data={"place": ""})
        self.assertEqual(self.areas()[1][:2], (None, None))
        self.assertEqual(self.owner.post("/ro/8/attachments/1/place", data={"place": "area:Nope"}).status_code, 422)

    def test_moving_is_scoped_to_the_job_and_needs_sign_in(self):
        self.owner.post("/ro/8/attachments", files=[("files", ("b.png", PNG, "image/png"))])
        self.assertEqual(self.owner.post("/ro/9/attachments/1/place", data={"place": "area:Brakes"}).status_code, 404)
        self.assertEqual(self.public.post("/ro/8/attachments/1/place", data={"place": "area:Brakes"}).headers["location"], "/login")

    def test_approval_page_labels_item_photos(self):
        self.area_upload(self.owner, "Brakes", visibility="customer")
        page = self.public.get("/sign/ro/synthetic-8").text
        self.assertIn("/status/synthetic-8/files/1", page)
        photos = page[page.index('id="inspection-photos"'):]
        self.assertIn("Brakes", photos[:2000])


if __name__ == "__main__":
    unittest.main()
