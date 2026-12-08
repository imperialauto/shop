"""Keeping customer history right on its own (Dec 8): vehicle details filled from the VIN, link opens that only count
the customer, and past work (paid outside a dashboard job) put into a vehicle's history.

Outcome checks: the right fields filled and nothing overwritten, the right count of opens, and past work that shows
on the fleet link with its date, total and $0 due. The VIN decoder is faked; nothing calls NHTSA, texts or emails."""
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import HTTPException

from test_fleet_links import TIGUAN_TOKEN, X3_TOKEN, _Fleet, amounts

from app import agent_connector, agent_keys, customer_links, past_work, vehicle_details
from app.models import JobDeposit, LineItem, RepairOrder, Vehicle

BMW_X3 = {"Results": [{"ErrorCode": "0", "ModelYear": "2016", "Make": "BMW", "Model": "X3", "Series": "",
                       "Trim": "xDrive28i", "DisplacementL": "2.0", "EngineCylinders": "4",
                       "Turbo": "Yes", "FuelTypePrimary": "Gasoline"}]}
TIGUAN = {"Results": [{"ErrorCode": "0", "ModelYear": "2020", "Make": "VOLKSWAGEN", "Model": "Tiguan", "Trim": "SE",
                       "DisplacementL": "2.0", "EngineCylinders": "4", "Turbo": "Yes",
                       "FuelTypePrimary": "Gasoline"}]}
BAD = {"Results": [{"ErrorCode": "11 - Incorrect Model Year", "Make": "", "Model": ""}]}


class FakeDecoder:
    def __init__(self, by_vin):
        self.by_vin = by_vin
        self.calls = []

    def get(self, url, **kw):
        vin = url.split("decodevinvalues/")[1].split("?")[0]
        self.calls.append(vin)
        body = self.by_vin.get(vin, BAD)

        class R:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return body
        return R()


class _Key(_Fleet):
    def key(self, scopes=("customers:write", "estimates:write", "payments:write")):
        if not getattr(self, "_key_id", None):
            self._key_id, _ = self.issue(list(scopes))
        return self._key_id

    def call(self, name, **args):
        scope, _desc, model, fn, _ro = agent_connector.TOOLS[name]
        with self.Session() as db:
            key = db.get(agent_keys.AgentKey, self.key())
            return fn(db, key, model(**args))


class VehicleDetailsFromTheVin(_Key):
    def setUp(self):
        super().setUp()
        vehicle_details._skip.clear()
        with self.Session() as db:
            x3 = db.get(Vehicle, 2)
            x3.year, x3.model = None, "X1/X3 (confirm)"
            tiguan = db.get(Vehicle, 1)
            tiguan.year = None
            db.commit()
        self.decoder = FakeDecoder({"5UXWX9C50G0000002": BMW_X3, "3VV3B7AX6LM000001": TIGUAN})

    def test_fills_blank_year_and_unsure_model_and_notes_where_it_came_from(self):
        with self.Session() as db:
            out = vehicle_details.refresh_one(db, db.get(Vehicle, 2), self.decoder)
            db.commit()
            x3 = db.get(Vehicle, 2)
            self.assertEqual((x3.year, x3.make, x3.model), (2016, "BMW", "X3"))
            self.assertIn("year 2016", out["changed"])
            self.assertTrue(any(c.startswith("model X3") for c in out["changed"]))
            self.assertIn("filled from the VIN (NHTSA)", x3.notes or "")
            self.assertIn("2.0L 4-cyl Turbo", x3.notes or "")

    def test_never_overwrites_a_filled_field(self):
        with self.Session() as db:
            tiguan = db.get(Vehicle, 1)
            tiguan.model = "Tiguan SEL"  # what the shop typed stays
            db.commit()
            vehicle_details.refresh_one(db, tiguan, self.decoder)
            db.commit()
            tiguan = db.get(Vehicle, 1)
            self.assertEqual(tiguan.model, "Tiguan SEL")
            self.assertEqual(tiguan.year, 2020)
            self.assertEqual(tiguan.make, "Volkswagen")  # not changed to all caps

    def test_a_vin_for_another_make_is_left_alone(self):
        self.decoder.by_vin["5UXWX9C50G0000002"] = TIGUAN
        with self.Session() as db:
            out = vehicle_details.refresh_one(db, db.get(Vehicle, 2), self.decoder)
            db.commit()
            x3 = db.get(Vehicle, 2)
            self.assertEqual(out["changed"], [])
            self.assertEqual(x3.model, "X1/X3 (confirm)")
            self.assertIsNone(x3.year)
            self.assertIn("check the VIN", out["result"])

    def test_a_vin_that_doesnt_decode_changes_nothing(self):
        self.decoder.by_vin["5UXWX9C50G0000002"] = BAD
        with self.Session() as db:
            out = vehicle_details.refresh_one(db, db.get(Vehicle, 2), self.decoder)
            self.assertEqual(out["changed"], [])
            self.assertIsNone(db.get(Vehicle, 2).year)

    def test_the_regular_sweep_fills_every_vehicle_that_needs_it_and_skips_finished_ones(self):
        with self.Session() as db:
            db.get(Vehicle, 3).vin = None  # no VIN: nothing to look up
            db.commit()
            vehicle_details.sweep(db, self.decoder)
            self.assertEqual(sorted(self.decoder.calls), ["3VV3B7AX6LM000001", "5UXWX9C50G0000002"])
            self.decoder.calls.clear()
            vehicle_details.sweep(db, self.decoder)  # second run: nothing left to look up
            self.assertEqual(self.decoder.calls, [])
        part = self.fleet_part(self.page())
        self.assertIn("2016 BMW X3", part)
        self.assertIn("2020 Volkswagen Tiguan", part)
        self.assertNotIn("confirm", part)

    def test_agent_tool_fills_and_reports(self):
        with patch("httpx.Client") as client:
            client.return_value.__enter__.return_value = self.decoder
            out = self.call("refresh_vehicle_details", vehicle_id=2)
        self.assertEqual((out["year"], out["model"]), (2016, "X3"))


class OpensCountOnlyTheCustomer(_Key):
    PHONE = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"

    def opens(self, ro_id=28):
        with self.Session() as db:
            return customer_links.settings(db, ro_id)["open_count"]

    def test_a_customers_phone_counts(self):
        self.public.get(f"/status/{X3_TOKEN}", headers={"User-Agent": self.PHONE})
        self.assertEqual(self.opens(), 1)

    def test_previews_and_assistant_fetches_dont_count(self):
        for ua in ("Mozilla/5.0 (compatible; Google-PageRenderer; googlemessages)", "facebookexternalhit/1.1",
                   "Claude-User (claude-code)", "python-httpx/0.27", "", "Mozilla/5.0 HeadlessChrome/120"):
            self.public.get(f"/status/{X3_TOKEN}", headers={"User-Agent": ua})
        self.assertEqual(self.opens(), 0)

    def test_a_check_link_doesnt_count_and_a_wrong_code_does(self):
        good = customer_links.check_code(28)
        self.public.get(f"/status/{X3_TOKEN}?check={good}", headers={"User-Agent": self.PHONE})
        self.assertEqual(self.opens(), 0)
        self.public.get(f"/status/{X3_TOKEN}?check=0000", headers={"User-Agent": self.PHONE})
        self.assertEqual(self.opens(), 1)
        self.assertNotEqual(customer_links.check_code(28), customer_links.check_code(26))

    def test_get_customer_link_gives_a_check_url(self):
        out = self.call("get_customer_link", job_id=28)
        self.assertTrue(out["check_url"].startswith(out["url"] + "?check="))
        self.assertEqual(self.opens(), 0)

    def test_correcting_opens_only_goes_down(self):
        for _ in range(3):
            self.public.get(f"/status/{X3_TOKEN}", headers={"User-Agent": self.PHONE})
        self.assertEqual(self.opens(), 3)
        with self.assertRaises(HTTPException):
            self.call("correct_link_opens", job_id=28, open_count=5, reason="test going up")
        out = self.call("correct_link_opens", job_id=28, open_count=1, reason="two were the shop's own looks")
        self.assertEqual(out["open_count"], 1)
        out = self.call("correct_link_opens", job_id=28, open_count=0, reason="none were the customer")
        self.assertEqual(out["open_count"], 0)
        self.assertIsNone(out["opened"])


class PastWorkInHistory(_Key):
    LINES = [{"description": "Diagnostic", "unit_price": 75},
             {"description": "Blower motor replacement labor", "unit_price": 50},
             {"description": "Blower motor", "item_type": "part", "unit_price": 95}]

    def add(self, **over):
        done = (datetime.now(timezone.utc) - timedelta(days=4)).date()
        args = dict(customer_id=1, vehicle_id=1, done_on=done.isoformat(), summary="Blower motor replaced",
                    lines=self.LINES, paid=220, method="quickbooks", reference="QB-SR-1000000002",
                    paid_on=(done + timedelta(days=1)).isoformat())
        args.update(over)
        return self.call("add_past_work", **args), done

    def test_paid_blower_job_shows_on_the_tiguan_with_its_date_and_nothing_due(self):
        out, done = self.add()
        self.assertEqual((out["total"], out["paid"], out["balance"]), (220.0, 220.0, 0.0))
        self.assertEqual(out["status"], "delivered")
        with self.Session() as db:
            ro = db.get(RepairOrder, out["job_id"])
            self.assertEqual(ro.created_at.date(), done)  # noon Phoenix is the same UTC day
            self.assertTrue(all(li.approval == "approved" and li.completed_at for li in ro.line_items))
            dep = db.query(JobDeposit).filter_by(repair_order_id=ro.id).one()
            self.assertEqual((dep.amount, dep.method, dep.reference), (220, "quickbooks", "QB-SR-1000000002"))
        part = self.fleet_part(self.page(X3_TOKEN))
        tiguan = part[part.index('data-vehicle-id="1"'):]
        tiguan = tiguan[:tiguan.index("</article>")]
        self.assertIn(f'data-ro="{out["job_id"]}"', tiguan)
        self.assertIn("Blower motor", tiguan)
        shown = dict(zip(__import__("re").findall(r'data-ro="(\d+)"', part), amounts(part, "data-total")))
        self.assertEqual(shown[str(out["job_id"])], 220.0)
        # Money due across vehicles is still only the battery job.
        self.assertEqual(amounts(part, "data-balance")[0], round(self.bill(26)["balance"], 2))

    def test_refuses_someone_elses_vehicle_a_future_day_and_overpaying(self):
        for over in ({"vehicle_id": 3},
                     {"done_on": (date.today() + timedelta(days=3)).isoformat()},
                     {"done_on": "2020-01-01"},
                     {"paid": 500},
                     {"method": "bitcoin"}):
            with self.assertRaises(HTTPException):
                self.add(**over)
        with self.Session() as db:
            self.assertEqual(db.query(RepairOrder).count(), 5)  # nothing half-made

    def test_unpaid_past_work_shows_what_is_owed(self):
        out, _ = self.add(paid=0, method="", reference="", paid_on="")
        self.assertEqual(out["balance"], 220.0)



class WorkClockDaysAddUp(unittest.TestCase):
    def test_a_clock_across_midnight_splits_without_losing_a_second(self):
        from app.shop_board import _split_by_day
        end = datetime(2026, 12, 8, 7, 55, 0, 371000, tzinfo=timezone.utc)  # 12:55 AM in Phoenix
        start = end - timedelta(hours=2) + timedelta(microseconds=500000)
        days = _split_by_day(start, end)
        self.assertEqual(sorted(days), ["2026-12-07", "2026-12-08"])
        self.assertEqual(sum(days.values()), int((end - start).total_seconds()))


if __name__ == "__main__":
    unittest.main()
