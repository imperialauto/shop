"""Fleet customers on their customer link: every vehicle they have with us, each vehicle's past visits with the
right totals, and a Book service button per vehicle (app/fleet_links.py).

Outcome checks: the right vehicles (theirs, never someone else's), the right visits under each vehicle, totals and
balances that match the bill on each visit's own link to the cent, cancelled visits and shop-only lines left out,
and the section only for fleet customers (not individuals, not U-Haul, not when the office switch is off).
Made-up data, private database. Nothing texts or emails anyone."""
import re
import unittest
from datetime import datetime, timedelta, timezone

from test_agent_api import _Setup

from app import customer_links, fleet_links
from app.models import Customer, JobDeposit, LineItem, RepairOrder, Vehicle

TIGUAN_TOKEN = "fleet-tiguan-" + "t" * 30
X3_TOKEN = "fleet-x3-" + "x" * 30
OLD_TOKEN = "fleet-old-" + "o" * 30
OTHER_TOKEN = "other-person-" + "p" * 30


def amounts(page, attr):
    return [float(v) for v in re.findall(rf'{attr}="([\d.]+)"', page)]


class _Fleet(_Setup):
    """Shaped like Dwight: a 2020 Tiguan (battery job, done, owes $231.70) and a 2016 X3 (inspection + oil change,
    waiting on approval), plus an older paid Tiguan visit, a cancelled one, and another customer's truck."""

    def setUp(self):
        super().setUp()
        now = datetime.now(timezone.utc)
        with self.Session() as db:
            db.add(Customer(id=1, first_name="Dwight", last_name="Sample", phone="(630) 555-0100",
                            customer_type="fleet", fleet_name="Sample Rentals"))
            db.add(Vehicle(id=1, customer_id=1, year=2020, make="Volkswagen", model="Tiguan", vin="3VV3B7AX6LM000001"))
            db.add(Vehicle(id=2, customer_id=1, year=2016, make="BMW", model="X3", vin="5UXWX9C50G0000002"))
            db.add(Customer(id=2, first_name="Sam", last_name="Other", phone="(602) 555-0101"))
            db.add(Vehicle(id=3, customer_id=2, year=2010, make="Ford", model="F-150"))
            db.add_all([
                RepairOrder(id=20, customer_id=1, vehicle_id=1, status="delivered", public_token=OLD_TOKEN,
                            created_at=now - timedelta(days=40), mileage_in=48000),
                RepairOrder(id=21, customer_id=1, vehicle_id=1, status="cancelled", created_at=now - timedelta(days=20)),
                RepairOrder(id=26, customer_id=1, vehicle_id=1, status="complete", public_token=TIGUAN_TOKEN,
                            created_at=now - timedelta(days=2), mileage_in=50100),
                RepairOrder(id=28, customer_id=1, vehicle_id=2, status="waiting_approval", public_token=X3_TOKEN,
                            created_at=now - timedelta(days=1)),
                RepairOrder(id=30, customer_id=2, vehicle_id=3, status="complete", public_token=OTHER_TOKEN,
                            created_at=now - timedelta(days=1)),
            ])
            db.add_all([
                # Old Tiguan visit: $100 oil change, paid.
                LineItem(id=1, repair_order_id=20, description="Oil change", item_type="labor", quantity=1,
                         unit_price=100, approval="approved"),
                # Cancelled visit: never shown.
                LineItem(id=2, repair_order_id=21, description="Secret cancelled work", item_type="labor",
                         quantity=1, unit_price=999, approval="approved"),
                # Battery job: $75 labor + $142 battery (+ 9.2% tax on the part = $13.06) = $230.06.
                LineItem(id=3, repair_order_id=26, description="Battery replacement", item_type="labor", quantity=1,
                         unit_price=75, approval="approved"),
                LineItem(id=4, repair_order_id=26, description="Battery H5", item_type="part", quantity=1,
                         unit_price=142, approval="approved"),
                LineItem(id=5, repair_order_id=26, description="SHOP ONLY: renter left keys in the box",
                         item_type="misc", quantity=1, unit_price=0, approval="approved"),
                LineItem(id=6, repair_order_id=26, description="Wiper blades", item_type="part", quantity=1,
                         unit_price=40, approval="declined"),
                # X3: inspection + oil change, waiting.
                LineItem(id=7, repair_order_id=28, description="Basic inspection", item_type="labor", quantity=1,
                         unit_price=75, approval="pending"),
                LineItem(id=8, repair_order_id=28, description="Oil change", item_type="labor", quantity=1,
                         unit_price=129.99, approval="pending"),
                LineItem(id=9, repair_order_id=30, description="Brake job", item_type="labor", quantity=1,
                         unit_price=400, approval="approved"),
            ])
            db.add(JobDeposit(repair_order_id=20, amount=100, method="zelle", recorded_by="owner"))
            db.commit()
        from fastapi.testclient import TestClient
        from app.main import app
        self.public = TestClient(app, follow_redirects=False)

    def page(self, token=X3_TOKEN):
        r = self.public.get(f"/status/{token}")
        self.assertEqual(r.status_code, 200, r.text[:300])
        return r.text

    def bill(self, ro_id):
        with self.Session() as db:
            return customer_links.bill(db.get(RepairOrder, ro_id))

    def fleet_part(self, page):
        start = page.index('id="fleet"')
        return page[start:]


class ShowsTheWholeFleet(_Fleet):
    def test_every_vehicle_of_theirs_and_none_of_anyone_elses(self):
        page = self.page()
        part = self.fleet_part(page)
        self.assertIn("All your vehicles", part)
        self.assertIn("Sample Rentals", part)
        self.assertEqual(sorted(re.findall(r'data-vehicle-id="(\d+)"', part)), ["1", "2"])
        self.assertIn("2020 Volkswagen Tiguan", part)
        self.assertIn("2016 BMW X3", part)
        self.assertNotIn("F-150", page)
        self.assertNotIn("Brake job", page)
        self.assertIn('data-count="2"', part)  # vehicle count
        self.assertIn('id="fleet-jump"', page)  # button at the top of the page

    def test_this_visits_vehicle_comes_first(self):
        part = self.fleet_part(self.page(X3_TOKEN))
        self.assertEqual(re.findall(r'data-vehicle-id="(\d+)"', part)[0], "2")
        part = self.fleet_part(self.page(TIGUAN_TOKEN))
        self.assertEqual(re.findall(r'data-vehicle-id="(\d+)"', part)[0], "1")

    def test_each_vehicle_has_its_own_visits_newest_first_and_cancelled_ones_hidden(self):
        part = self.fleet_part(self.page())
        self.assertEqual(re.findall(r'data-ro="(\d+)"', part), ["28", "26", "20"])
        self.assertNotIn("Secret cancelled work", part)
        self.assertNotIn('data-ro="21"', part)
        self.assertNotIn('data-ro="30"', part)
        tiguan = part[part.index('data-vehicle-id="1"'):]
        tiguan = tiguan[:tiguan.index("</article>")]
        self.assertEqual(re.findall(r'data-ro="(\d+)"', tiguan), ["26", "20"])

    def test_visit_totals_match_each_visits_own_bill_to_the_cent(self):
        part = self.fleet_part(self.page())
        shown = dict(zip(re.findall(r'data-ro="(\d+)"', part), amounts(part, "data-total")))
        for ro_id in (20, 26, 28):
            self.assertEqual(shown[str(ro_id)], round(self.bill(ro_id)["total"], 2), ro_id)
        self.assertEqual(shown["26"], round(75 + 142 + round(142 * 0.092, 2), 2))
        self.assertEqual(shown["20"], 100.0)

    def test_balance_counts_only_finished_unpaid_visits(self):
        page = self.page()
        part = self.fleet_part(page)
        # Tiguan battery job is done and unpaid; the old visit is paid; the X3 is still an estimate.
        expected = round(self.bill(26)["balance"], 2)
        self.assertEqual(amounts(part, "data-balance")[0], expected)
        self.assertIn(f"${expected:,.2f} due across your vehicles", part)
        self.assertIn("Estimate", part)  # the X3 visit reads as an estimate, not money due

    def test_work_is_in_plain_words_without_shop_only_or_declined_lines(self):
        part = self.fleet_part(self.page())
        self.assertIn("Battery replacement", part)
        self.assertIn("Oil change", part)
        self.assertNotIn("renter left keys", part)
        self.assertNotIn("SHOP ONLY", part)
        self.assertNotIn("Wiper blades", part)

    def test_other_visits_link_to_their_own_pages_and_this_one_does_not(self):
        part = self.fleet_part(self.page(X3_TOKEN))
        self.assertIn(f'href="/status/{TIGUAN_TOKEN}"', part)
        self.assertIn(f'href="/status/{OLD_TOKEN}"', part)
        self.assertNotIn(f'href="/status/{X3_TOKEN}"', part)
        self.assertNotIn(OTHER_TOKEN, part)
        self.assertIn("You're on this visit's page.", part)

    def test_book_buttons_carry_this_link_and_each_vehicle(self):
        part = self.fleet_part(self.page())
        self.assertIn(f"/site/book?fleet={X3_TOKEN}&amp;vehicle=new", part)
        self.assertIn(f"/site/book?fleet={X3_TOKEN}&amp;vehicle=1", part)
        self.assertIn(f"/site/book?fleet={X3_TOKEN}&amp;vehicle=2", part)
        self.assertNotIn("vehicle=3", part)


class OnlyForFleetCustomers(_Fleet):
    def set_customer(self, **fields):
        with self.Session() as db:
            customer = db.get(Customer, 1)
            for key, value in fields.items():
                setattr(customer, key, value)
            db.commit()

    def test_individual_customers_see_no_fleet_section(self):
        self.set_customer(customer_type="individual", fleet_name=None)
        page = self.page()
        self.assertNotIn('id="fleet"', page)
        self.assertNotIn('id="fleet-jump"', page)
        self.assertNotIn(TIGUAN_TOKEN, page)

    def test_u_haul_is_left_out(self):
        self.set_customer(fleet_name="U-Haul Phoenix")
        self.assertNotIn('id="fleet"', self.page())

    def test_the_office_switch_turns_it_off_for_one_job(self):
        self.assertIn("fleet", customer_links.SHOWS)
        with self.Session() as db:
            shows = customer_links.settings(db, 28)["shows"]
            shows["fleet"] = False
            customer_links.save(db, 28, "owner", shows=shows)
            db.commit()
        self.assertNotIn('id="fleet"', self.page(X3_TOKEN))
        self.assertIn('id="fleet"', self.page(TIGUAN_TOKEN))  # other jobs keep it

    def test_fleet_label_falls_back_to_their_name(self):
        self.set_customer(fleet_name=None)
        self.assertIn("Dwight Sample", self.fleet_part(self.page()))

    def test_a_placeholder_first_name_greets_as_there(self):
        self.set_customer(first_name="Unknown", last_name="(4220)", fleet_name=None)
        page = self.page()
        self.assertIn("Hi there, here&#39;s your visit", page.replace("'", "&#39;"))
        self.assertNotIn("Unknown", page)
        self.set_customer(first_name="Dwight")
        self.assertIn("Hi Dwight", self.page())

    def test_a_placeholder_name_from_quo_never_shows(self):
        self.set_customer(fleet_name=None, first_name="Unknown", last_name="(4220)")
        part = self.fleet_part(self.page())
        self.assertNotIn("Unknown", part)
        self.assertNotIn("4220", part)
        self.assertIn("All your vehicles", part)
        with self.Session() as db:
            self.assertEqual(fleet_links.fleet_label(db.get(Customer, 1)), "")


class BookingLookup(_Fleet):
    def test_booking_customer_only_accepts_their_own_vehicles(self):
        with self.Session() as db:
            found = fleet_links.booking_customer(db, X3_TOKEN, "1")
            self.assertEqual((found["customer"].id, found["vehicle"].id), (1, 1))
            self.assertIsNone(fleet_links.booking_customer(db, X3_TOKEN, "3"))      # someone else's truck
            self.assertIsNone(fleet_links.booking_customer(db, X3_TOKEN, "999"))
            self.assertIsNone(fleet_links.booking_customer(db, "made-up", "1"))
            self.assertIsNone(fleet_links.booking_customer(db, OTHER_TOKEN, "3"))   # not a fleet customer
            new = fleet_links.booking_customer(db, X3_TOKEN, "new")
            self.assertEqual(new["customer"].id, 1)
            self.assertIsNone(new["vehicle"])


if __name__ == "__main__":
    unittest.main()
