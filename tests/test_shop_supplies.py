"""Automatic shop supplies: 8% of labor, $35 max, skipped on diag-only, oil change, battery test and U-Haul
jobs, raised by editing the line, waived by removing it. Made-up data, private database; nothing is texted."""
import json

from test_agent_api import _Setup

from app import business_settings as store
from app import shop_supplies
from app.models import Customer, LineItem, RepairOrder, Vehicle

RULE = {"on": True, "rate": 0.08, "cap": 35}
AUTO = "Shop supplies (8% of labor, $35 max)"


class ShopSuppliesTests(_Setup):
    def setUp(self):
        super().setUp()
        with self.Session() as db:
            db.add(Customer(id=1, first_name="Pat", last_name="Sample", phone="(602) 555-0100"))
            db.add(Customer(id=2, first_name="Fleet", last_name="Desk", fleet_name="U-Haul Shop 478000"))
            db.add(Vehicle(id=1, customer_id=1, year=2018, make="Ram", model="1500"))
            db.add(Vehicle(id=2, customer_id=2, year=2020, make="Ford", model="E-350"))
            db.add(RepairOrder(id=1, customer_id=1, vehicle_id=1, status="diagnosing", public_token="t1"))
            db.add(RepairOrder(id=2, customer_id=2, vehicle_id=2, status="diagnosing", public_token="t2"))
            db.commit()

    def turn_on(self, **extra):
        with self.Session() as db:
            store.save(db, "shop_supplies_rules", {**RULE, **extra}, "owner")
            db.commit()
        store.clear_cache()

    def add(self, description, hours=1.0, price=150.0, job=1, item_type="labor", **kw):
        with self.Session() as db:
            li = LineItem(repair_order_id=job, description=description, item_type=item_type,
                          quantity=hours, unit_price=price, **kw)
            db.add(li)
            db.commit()
            return li.id

    def supplies(self, job=1):
        with self.Session() as db:
            return [(li.description, round(li.total, 2), li.item_type, li.taxable)
                    for li in db.query(LineItem).filter_by(repair_order_id=job).all()
                    if "upplies" in li.description]

    def test_off_until_the_owner_turns_it_on(self):
        self.add("Replace front brake pads", 2)
        self.assertEqual(self.supplies(), [])

    def test_eight_percent_of_labor_up_to_35(self):
        self.turn_on()
        self.add("Replace front brake pads", 2)  # $300 labor
        self.assertEqual(self.supplies(), [(AUTO, 24.0, "misc", False)])
        self.add("Rotors", 1, 120, item_type="part")  # parts don't count
        self.assertEqual(self.supplies(), [(AUTO, 24.0, "misc", False)])
        self.add("Replace rear brake pads", 3)  # $750 labor -> $60, capped
        self.assertEqual(self.supplies(), [(AUTO, 35.0, "misc", False)])

    def test_job_page_add_line_gets_supplies(self):
        self.turn_on()
        owner = self.sign_in("owner")
        r = owner.post("/ro/1/add-line-item", data={"description": "Water pump", "item_type": "labor",
                                                   "quantity": "2.5", "unit_price": "150"})
        self.assertIn(r.status_code, (302, 303))
        self.assertEqual(self.supplies(), [(AUTO, 30.0, "misc", False)])

    def test_skipped_on_diag_oil_and_battery_test_only(self):
        self.turn_on()
        self.add("Diagnostic fee", 1)
        self.add("Battery test", 0.2)
        self.add("Oil change, full synthetic", 0.5)
        self.assertEqual(self.supplies(), [])
        self.add("Replace starter", 2)  # real repair: now the whole job's labor counts
        self.assertEqual(self.supplies(), [(AUTO, 35.0, "misc", False)])

    def test_skipped_on_uhaul_jobs(self):
        self.turn_on()
        self.add("Replace brake pads", 3, job=2)
        self.assertEqual(self.supplies(job=2), [])

    def test_declined_labor_does_not_count_and_removing_labor_removes_supplies(self):
        self.turn_on()
        keep = self.add("Replace brake pads", 1)
        self.add("Replace struts", 4, approval="declined")
        self.assertEqual(self.supplies(), [(AUTO, 12.0, "misc", False)])
        with self.Session() as db:
            db.delete(db.get(LineItem, keep))
            db.commit()
        self.assertEqual(self.supplies(), [])

    def test_existing_shop_supplies_line_is_left_alone(self):
        self.add("Shop supplies", 1, 18, item_type="misc")
        self.turn_on()
        self.add("Replace brake pads", 3)
        self.assertEqual(self.supplies(), [("Shop supplies", 18.0, "misc", True)])

    def test_editing_the_amount_raises_it_for_good(self):
        self.turn_on()
        self.add("Replace head gasket", 2)
        with self.Session() as db:
            auto = next(li for li in db.query(LineItem).all() if li.description == AUTO)
            auto.unit_price = 60.0
            db.commit()
        self.add("Replace thermostat", 1)
        self.assertEqual(self.supplies(), [("Shop supplies", 60.0, "misc", False)])

    def test_removing_the_line_waives_it_on_that_job(self):
        self.turn_on()
        self.add("Replace brake pads", 2)
        with self.Session() as db:
            db.delete(next(li for li in db.query(LineItem).all() if li.description == AUTO))
            db.commit()
        store.clear_cache()
        self.add("Replace rotors", 1)
        self.assertEqual(self.supplies(), [])
        self.assertEqual(shop_supplies.rules()["waived"], [1])
        self.add("Replace brake pads", 3, job=2)  # other jobs unaffected (U-Haul still skipped)
        with self.Session() as db:
            db.add(RepairOrder(id=3, customer_id=1, vehicle_id=1, status="diagnosing", public_token="t3"))
            db.commit()
        self.add("Replace alternator", 1, job=3)
        self.assertEqual(self.supplies(job=3), [(AUTO, 12.0, "misc", False)])

    def test_sent_supplies_line_is_not_changed(self):
        self.turn_on()
        self.add("Replace brake pads", 1)
        with self.Session() as db:
            for li in db.query(LineItem).all():
                li.approval = "pending"
            db.commit()
        self.add("Replace calipers", 2)
        self.assertEqual(self.supplies(), [(AUTO, 12.0, "misc", False)])

    def test_finished_jobs_are_never_touched(self):
        self.turn_on()
        with self.Session() as db:
            db.get(RepairOrder, 1).status = "delivered"
            db.commit()
        self.add("Replace brake pads", 2)
        self.assertEqual(self.supplies(), [])

    def test_owner_sets_the_rule_on_the_settings_page(self):
        owner = self.sign_in("owner")
        page = owner.get("/settings/business").text
        self.assertIn('name="shop_supplies_on"', page)
        from test_business_settings import form
        r = owner.post("/settings/business", data=form(shop_supplies_shown="1", shop_supplies_on="on",
                                                       shop_supplies_percent="8", shop_supplies_cap="35"))
        self.assertEqual(r.status_code, 303)
        store.clear_cache()
        saved = json.loads(store.raw("shop_supplies_rules"))
        self.assertEqual((saved["on"], saved["rate"], saved["cap"]), (True, 0.08, 35.0))
        self.add("Replace brake pads", 2)
        self.assertEqual(self.supplies(), [(AUTO, 24.0, "misc", False)])
        bad = owner.post("/settings/business", data=form(shop_supplies_shown="1", shop_supplies_percent="lots",
                                                         shop_supplies_cap="35"))
        self.assertEqual(bad.status_code, 422)
