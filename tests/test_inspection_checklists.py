"""Inspection checklists by vehicle. Made-up data, private database, nothing is sent."""
import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import business_settings as store
from app import inspection_checklists as checklists
from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Customer, RepairOrder, RoInspectionItem, User, Vehicle

PASSWORD = "fixture-password-1"


def job(make="", model="", engine="", fleet="", first="", last=""):
    return NS(id=1, customer=NS(fleet_name=fleet, first_name=first, last_name=last),
              vehicle=NS(make=make, model=model, trim="", engine=engine))


class AutoPickTests(unittest.TestCase):
    def test_vehicles_get_the_list_that_fits(self):
        self.assertEqual(checklists.auto_key(job("Honda", "Civic", "2.0L I4")), "car")
        self.assertEqual(checklists.auto_key(job("Ford", "F-250", "6.7L Power Stroke V8")), "diesel")
        self.assertEqual(checklists.auto_key(job("Ram", "2500", "6.7L Cummins")), "diesel")
        self.assertEqual(checklists.auto_key(job("Chevrolet", "Silverado 2500HD", "6.6L Duramax")), "diesel")
        self.assertEqual(checklists.auto_key(job("Ford", "F-250", "6.2L V8")), "car")
        self.assertEqual(checklists.auto_key(job("Mercedes-Benz", "Sprinter 2500", "2.1L diesel")), "sprinter")
        self.assertEqual(checklists.auto_key(job("Freightliner", "Cascadia")), "semi")
        self.assertEqual(checklists.auto_key(job("Volvo", "VNL 860")), "semi")
        self.assertEqual(checklists.auto_key(job("Volvo", "S80")), "car")
        self.assertEqual(checklists.auto_key(job("Ford", "E-450", "6.8L V10", fleet="U-Haul Shop 478000")), "uhaul")

    def test_gas_vehicles_never_get_or_see_diesel_lists(self):
        gas_sprinter = job("Mercedes-Benz", "Sprinter 2500", "2.0L I4 gas")
        self.assertEqual(checklists.auto_key(gas_sprinter), "car")
        self.assertEqual(checklists.auto_key(job("Ford", "Transit Connect", "2.5L I4")), "car")
        keys = [c["key"] for c in checklists.choices_for(job("Honda", "Civic", "2.0L I4"))]
        self.assertEqual(keys, ["car", "uhaul"])
        self.assertNotIn("diesel", [c["key"] for c in checklists.choices_for(job("Ford", "F-250", "6.2L V8"))])
        # engine not filled in yet: everything stays on offer
        self.assertIn("diesel", [c["key"] for c in checklists.choices_for(job("Ford", "F-250", ""))])
        self.assertIn("diesel", [c["key"] for c in checklists.choices_for(job("Ram", "2500", "6.7L Cummins"))])

    def test_car_list_is_the_same_ten_areas_as_before(self):
        from app.routes import ro_evidence
        self.assertEqual(checklists.by_key("car")["items"], list(ro_evidence.INSPECTION_AREAS))


class ChecklistPageTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = override
        self.store_patch = patch.object(store, "SessionLocal", self.Session)
        self.store_patch.start()
        store.clear_cache()
        self.read_only = app.state.read_only
        app.state.read_only = False
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            db.add(User(id=2, username="tech", password_hash=hash_password(PASSWORD), role="tech"))
            db.add(Customer(id=1, first_name="Pat", last_name="Sample", phone="+16025550100"))
            db.add(Vehicle(id=1, customer_id=1, year=2019, make="Ram", model="3500", engine="6.7L Cummins"))
            db.add(RepairOrder(id=5, customer_id=1, vehicle_id=1, status="intake", public_token="synthetic-5"))
            db.commit()

    def tearDown(self):
        self.store_patch.stop()
        store.clear_cache()
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def sign_in(self, name="owner"):
        client = TestClient(app, follow_redirects=False)
        client.post("/login", data={"username": name, "password": PASSWORD})
        return client

    def saved(self):
        with self.Session() as db:
            return {r.area: r.condition for r in db.query(RoInspectionItem).filter_by(repair_order_id=5)}

    def test_diesel_job_shows_the_diesel_list_and_saves_its_areas(self):
        owner = self.sign_in()
        page = owner.get("/ro/5").text
        self.assertIn("Glow plugs or grid heater", page)
        self.assertIn('name="area_0" value="Tires and tread"', page)
        r = owner.post("/ro/5/inspection", data={"area_0": "Tires and tread", "cond_0": "good",
                                                 "area_1": "Glow plugs or grid heater", "cond_1": "now", "note_1": "Cyl 3 open"})
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.saved(), {"Tires and tread": "good", "Glow plugs or grid heater": "now"})

    def test_switching_keeps_checked_areas_and_picking_the_fit_clears_the_switch(self):
        tech = self.sign_in("tech")
        tech.post("/ro/5/inspection", data={"area_0": "Turbo and boost leaks", "cond_0": "watch"})
        self.assertEqual(tech.post("/ro/5/inspection/checklist", data={"checklist": "car"}).status_code, 303)
        store.clear_cache()
        page = tech.get("/ro/5").text
        self.assertIn('<option value="car" selected', page)
        self.assertIn('value="Turbo and boost leaks"', page)  # still on the job as its own row
        self.assertEqual(self.saved(), {"Turbo and boost leaks": "watch"})
        tech.post("/ro/5/inspection/checklist", data={"checklist": "diesel"})
        store.clear_cache()
        self.assertEqual(json.loads(store.raw(checklists.PICKS) or "{}"), {})
        self.assertEqual(tech.post("/ro/5/inspection/checklist", data={"checklist": "nope"}).status_code, 422)

    def test_diesel_list_cannot_be_picked_on_a_gas_vehicle_and_an_old_pick_is_ignored(self):
        owner = self.sign_in()
        owner.post("/ro/5/inspection/checklist", data={"checklist": "semi"})
        with self.Session() as db:
            db.get(Vehicle, 1).engine = "6.4L HEMI V8"
            db.commit()
        store.clear_cache()
        page = owner.get("/ro/5").text
        self.assertIn('<option value="car" selected', page)
        self.assertNotIn('value="diesel"', page)
        self.assertNotIn('value="semi"', page)
        self.assertEqual(owner.post("/ro/5/inspection/checklist", data={"checklist": "diesel"}).status_code, 422)

    def test_old_form_without_area_names_still_uses_the_jobs_list(self):
        self.sign_in().post("/ro/5/inspection", data={"cond_0": "good"})
        self.assertEqual(self.saved(), {"Tires and tread": "good"})

    def test_owner_edits_lists_and_techs_cannot(self):
        self.assertEqual(self.sign_in("tech").get("/settings/inspection-checklists").status_code, 403)
        owner = self.sign_in()
        self.assertIn("Semi / 18-wheeler", owner.get("/settings/inspection-checklists").text)
        form = {}
        for i, c in enumerate(checklists.lists()):
            form.update({f"key_{i}": c["key"], f"name_{i}": c["name"], f"items_{i}": "\n".join(c["items"])})
        form["items_1"] = "Fuel filters\nInjectors\nFuel filters\n"
        form["remove_4"] = "on"
        n = len(checklists.lists())
        form.update({f"name_{n}": "Box truck", f"items_{n}": "Liftgate\nCargo box"})
        r = owner.post("/settings/inspection-checklists", data=form)
        self.assertEqual(r.headers["location"], "/settings/inspection-checklists?saved=1")
        store.clear_cache()
        self.assertEqual(checklists.by_key("diesel")["items"], ["Fuel filters", "Injectors"])
        self.assertIsNone(checklists.by_key("semi"))
        self.assertEqual(checklists.by_key("box-truck")["items"], ["Liftgate", "Cargo box"])
        self.assertIn("Injectors", owner.get("/ro/5").text)
        bad = owner.post("/settings/inspection-checklists", data={"name_0": "Car", "items_0": ""})
        self.assertEqual(bad.status_code, 422)
        owner.post("/settings/inspection-checklists", data={"reset": "1"})
        store.clear_cache()
        self.assertEqual(checklists.lists(), checklists.clean(checklists.DEFAULTS))


if __name__ == "__main__":
    unittest.main()
