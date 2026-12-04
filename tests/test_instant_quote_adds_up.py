"""Common-sense checks on instant website prices. Made-up data, private database, nothing is sent.

The page tests prove the price page opens and Hold this price works. These prove the number makes sense: for every
job in the price book, the total is exactly its lines plus tax on the parts, the held job comes to the same total,
and diesel, mobile and shop work each use their own rate."""
import os
import socket
import unittest
from unittest.mock import patch

import test_instant_quote as base

from app import instant_quote
from app.models import Customer, RepairOrder, Vehicle
from app.public_site import DIESEL_SERVICE_CALL, MobileZone
from app.routes.invoices import SHOP_TAX_RATE, totals_for

ZONE = MobileZone(20.0, 30)
# The published packages plus made-up jobs of every other kind: hourly at the shop or on site, a diesel-only job,
# and a fixed-price job done on site.
EXTRA_JOBS = [base.ALTERNATOR,
              {**base.ALTERNATOR, "key": "injector", "name": "Injector replacement", "hours": 3.0, "parts": 400.0,
               "rate": "diesel", "parts_words": ["injector"], "vehicles": []},
              {**base.ALTERNATOR, "key": "battery-swap", "name": "Battery swap", "hours": None, "labor": 60.0,
               "parts": 180.0, "supplies": False, "parts_words": ["battery"], "vehicles": []}]
CAR = (2016, "Toyota", "Camry")


def by_hand(lines) -> float:
    """The total worked out the plain way: every line, plus tax on the parts that are taxed."""
    subtotal = sum(q * p for _, _, q, p, _ in lines)
    parts = sum(q * p for _, kind, q, p, taxable in lines if kind == "part" and taxable is not False)
    return round(round(subtotal, 2) + round(parts * SHOP_TAX_RATE, 2), 2)


class InstantPriceAddsUp(unittest.TestCase):
    setUp = base.InstantQuoteTests.setUp
    tearDown = base.InstantQuoteTests.tearDown
    sign_in = base.InstantQuoteTests.sign_in
    on = base.InstantQuoteTests.on

    def every_price(self):
        for job in instant_quote.clean(instant_quote.DEFAULTS + EXTRA_JOBS):
            for where, zone in (("shop", None), ("onsite", ZONE)):
                for diesel in (False, True):
                    quote = instant_quote.price(None, job, *CAR, where=where, diesel=diesel, zone=zone)
                    if quote is not None:
                        yield f"{job['key']} {where}{' diesel' if diesel else ''}", quote

    def test_every_price_is_its_lines_plus_tax_on_parts(self):
        seen = []
        for name, quote in self.every_price():
            seen.append(name)
            self.assertEqual(quote.total, by_hand(quote.lines), name)
            self.assertGreater(quote.total, 0, name)
            for description, _, quantity, unit_price, _ in quote.lines:
                self.assertGreater(quantity * unit_price, 0, f"{name}: {description}")  # no free or negative lines
        # the sweep really covered the price book: shop, visit and diesel prices all came up
        self.assertGreaterEqual(len(seen), 8, seen)
        self.assertTrue(any(" onsite" in n for n in seen) and any(n.endswith("diesel") for n in seen), seen)

    def test_hourly_labor_is_hours_times_the_right_rate(self):
        expected = {"shop": 150.0, "mobile": 165.0, "diesel": 175.0}
        for name, quote in self.every_price():
            if quote.rate_kind == "package":
                continue
            self.assertEqual(quote.rate, expected[quote.rate_kind], name)
            labor = [p * q for _, kind, q, p, _ in quote.lines if kind == "labor"]
            self.assertEqual(labor, [round(quote.hours * quote.rate, 2)], name)
            if name.endswith("diesel"):
                self.assertEqual(quote.rate_kind, "diesel", name)  # diesel is never billed at a cheaper rate
            elif " onsite" in name and quote.job["rate"] != "diesel":
                self.assertEqual(quote.rate_kind, "mobile", name)

    def test_visits_charge_the_call_once_and_shop_work_charges_none(self):
        for name, quote in self.every_price():
            calls = [p for d, _, _, p, _ in quote.lines if "service call" in d.lower()]
            travel = [p for d, _, _, p, _ in quote.lines if d == "Travel"]
            if " shop" in name:
                self.assertEqual((calls, travel, quote.mobile_fee), ([], [], 0.0), name)
            elif quote.rate_kind == "diesel":
                self.assertEqual((calls, travel), ([DIESEL_SERVICE_CALL], []), name)  # $175 replaces call plus distance
            else:
                self.assertEqual((calls, travel), ([75.0], [ZONE.fee]), name)
                self.assertEqual(quote.mobile_fee, 75.0 + ZONE.fee, name)

    def test_the_held_job_comes_to_the_price_the_customer_saw(self):
        for job in instant_quote.jobs():
            quote = instant_quote.price(None, job, *CAR)
            if quote is None:
                continue
            with self.Session() as db:
                customer = Customer(first_name="Pat", last_name="Sample")
                db.add(customer)
                db.flush()
                car = Vehicle(customer_id=customer.id, year=2016, make="Toyota", model="Camry")
                db.add(car)
                db.flush()
                order = RepairOrder(customer_id=customer.id, vehicle_id=car.id, public_token="h" + job["key"])
                db.add(order)
                db.flush()
                lines = instant_quote.add_to_job(db, order, quote)
                self.assertEqual(totals_for(lines)[3], quote.total, job["key"])
                db.rollback()

    def test_the_page_and_the_held_job_show_the_same_number(self):
        data = {"job": "brakes-front-sedan", "where": "shop", "year": "2016", "make": "Toyota", "model": "Camry"}
        hold = {**data, "first_name": "Testy", "last_name": "Sampleton", "phone": "(602) 555-0144",
                "contact_method": "text"}
        from fastapi.testclient import TestClient
        from app.main import app
        visitor = TestClient(app, follow_redirects=False)
        with self.on(), patch.object(socket.socket, "connect", base.no_network):
            quote = instant_quote.price(None, instant_quote.find("brakes-front-sedan"), *CAR)
            shown = visitor.post("/site/quote", data=data).text
            self.assertIn(f"${quote.total:,.2f}", shown)
            self.assertEqual(visitor.post("/site/quote/hold", data=hold).status_code, 303)
            with self.Session() as db:
                order = db.query(RepairOrder).one()
                self.assertEqual(totals_for(order.line_items)[3], quote.total)
                order_id = order.id
            self.assertIn(f"${quote.total:,.2f}", self.sign_in().get(f"/ro/{order_id}").text)


if __name__ == "__main__":
    unittest.main()
