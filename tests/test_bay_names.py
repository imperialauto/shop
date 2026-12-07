"""One bay, however its name was typed: "Bay 1", "bay 1" and " BAY 1 " can't be double-booked.

New bay names are saved one way ("bay 1"), and rows saved earlier with other capitals or spaces are still
found by every conflict check, the calendar picker and the open-times list. Made-up data only."""
import unittest
from datetime import datetime, timedelta, timezone

from test_appointments_calendar_tab import _Calendar, phoenix_tomorrow_at

from types import SimpleNamespace

from app import appointment_feed, calendar_view
from app.appointment_model import Appointment, BookingSlot
from app.appointments import (PHOENIX, AppointmentValidationError, AppointmentWindow, canonical_resource, overlaps,
                              resource_key, validate_slot)
from app.routes.appointments import AppointmentInput, as_window, find_conflict
from app.routes.live import open_slots

SPELLINGS = ("Bay 1", "bay 1", " BAY 1 ", "bay  1", "Bay-1", "bay_1")


def window(resource, start=10, end=12):
    return AppointmentWindow(datetime(2026, 11, 2, start, tzinfo=PHOENIX), datetime(2026, 11, 2, end, tzinfo=PHOENIX), resource)


class BayRules(unittest.TestCase):
    def test_every_spelling_is_the_same_bay(self):
        for left in SPELLINGS:
            for right in SPELLINGS:
                self.assertTrue(overlaps(window(left), window(right, 11, 13)), (left, right))
        self.assertFalse(overlaps(window("Bay 1"), window("bay 2")))
        self.assertFalse(overlaps(window("Bay 1"), window("bay 10")))

    def test_conflict_is_refused_like_an_exact_match(self):
        hours = {0: (datetime.min.time().replace(hour=8), datetime.min.time().replace(hour=18))}
        with self.assertRaises(AppointmentValidationError) as exact:
            validate_slot(window("Bay 1", 11, 13), [window("Bay 1")], hours)
        with self.assertRaises(AppointmentValidationError) as spelled:
            validate_slot(window("bay 1", 11, 13), [window(" BAY 1 ")], hours)
        self.assertEqual(str(exact.exception), str(spelled.exception))

    def test_new_bay_names_are_saved_one_way(self):
        self.assertEqual({canonical_resource(s) for s in ("Bay 1", "bay 1", " BAY 1 ", "bay  1")}, {"bay 1"})
        self.assertEqual(canonical_resource(" Bay-1 "), "bay-1")  # online times' spelling, still the same bay
        self.assertEqual(resource_key("Bay-1"), resource_key("bay 1"))
        payload = AppointmentInput(repair_order_id=1, resource_id="  BAY   1 ", starts_at=datetime.now(timezone.utc),
                                   ends_at=datetime.now(timezone.utc) + timedelta(hours=1))
        self.assertEqual(payload.resource_id, "bay 1")

    def test_every_spelling_shows_as_the_same_bay_name(self):
        for spelling in SPELLINGS:
            self.assertEqual(appointment_feed.bay_label(SimpleNamespace(resource_id=spelling, location="shop")), "Bay 1")


class BayChecksOnSavedRows(_Calendar):
    def test_find_conflict_finds_a_row_saved_with_other_capitals(self):
        start = phoenix_tomorrow_at(10)
        taken = self.add(self.ids.job, start, resource=" Bay 1 ")  # an older row, saved as typed
        candidate = AppointmentWindow(start, start + timedelta(hours=1), "bay 1", 0, 60)
        with self.Session() as db:
            self.assertEqual(find_conflict(db, candidate).id, taken)
            self.assertIsNone(find_conflict(db, AppointmentWindow(start, start + timedelta(hours=1), "bay 2", 0, 60)))
            self.assertIsNone(find_conflict(db, as_window(db.get(Appointment, taken)), exclude_id=taken))

    def test_staff_booking_bay_1_when_Bay_1_is_taken_is_refused(self):
        start, end = phoenix_tomorrow_at(13), phoenix_tomorrow_at(14)
        self.add(self.ids.other, start, resource="Bay 1")
        client = self.sign_in()
        with self.postgres_shim():
            for typed in ("bay 1", " BAY 1 ", "Bay 1"):
                refused = client.post("/appointments/", json={"repair_order_id": self.ids.job, "resource_id": typed,
                                                              "starts_at": start.isoformat(), "ends_at": end.isoformat(),
                                                              "location": "shop", "travel_minutes": 0})
                self.assertEqual(refused.status_code, 409, typed)
            made = client.post("/appointments/", json={"repair_order_id": self.ids.job, "resource_id": " BAY  2 ",
                                                       "starts_at": start.isoformat(), "ends_at": end.isoformat(),
                                                       "location": "shop", "travel_minutes": 0})
            self.assertEqual(made.status_code, 201, made.text)
        with self.Session() as db:
            self.assertEqual(db.query(Appointment).count(), 2)
            self.assertEqual(db.get(Appointment, made.json()["id"]).resource_id, "bay 2")

    def test_calendar_picker_lists_one_bay_and_hides_times_taken_under_another_spelling(self):
        self.add(self.ids.other, phoenix_tomorrow_at(10), resource="BAY 1")
        self.add(self.ids.other, phoenix_tomorrow_at(15), resource="bay-1")
        with self.Session() as db:
            self.assertEqual(calendar_view.known_bays(db), ["bay 1"])
        day = phoenix_tomorrow_at(0).date().isoformat()
        html = self.sign_in().get(f"/appointments/calendar?ro={self.ids.job}&day={day}&bay=%20Bay%201%20").text
        for hour in (10, 11, 15, 16):
            self.assertNotIn(f'data-start="{phoenix_tomorrow_at(hour).isoformat()}"', html, hour)
        self.assertIn(f'data-start="{phoenix_tomorrow_at(8).isoformat()}"', html)
        self.assertIn(f'data-start="{phoenix_tomorrow_at(12).isoformat()}"', html)

    def test_open_time_is_hidden_and_not_listed_twice_under_another_spelling(self):
        start = phoenix_tomorrow_at(10)
        with self.Session() as db:
            db.add(BookingSlot(resource_id="bay 1", starts_at=start.astimezone(timezone.utc),
                               ends_at=(start + timedelta(hours=1)).astimezone(timezone.utc)))
            db.commit()
        client = self.sign_in()
        duplicate = client.post("/live/slots", json={"resource_id": " BAY 1", "starts_at": start.isoformat(),
                                                     "ends_at": (start + timedelta(hours=1)).isoformat()})
        self.assertEqual(duplicate.status_code, 409, duplicate.text)
        self.add(self.ids.other, start, resource=" Bay 1 ")
        with self.Session() as db:
            self.assertEqual(open_slots(db, datetime.now(timezone.utc)), [])
            self.assertEqual(db.query(BookingSlot).count(), 1)


if __name__ == "__main__":
    unittest.main()
