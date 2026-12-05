"""Common-sense outcome checks for website bookings, against a disposable local PostgreSQL database. Made-up data only.

The click-through tests prove the pages open and the buttons answer. These prove the result makes sense: the price a
customer is shown is the price on the job, the booking lands on the time they picked for the person and car they
typed, and a booking that is refused or abandoned leaves nothing half-made behind."""
import os
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import public_booking_postgres as base  # noqa: E402  sets up the disposable database and the made-up price list

from app.appointment_model import Appointment  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.dispatch_model import DispatchItem  # noqa: E402
from app.lead_model import ServiceLead  # noqa: E402
from app.models import Customer, RepairOrder, Vehicle  # noqa: E402
from app.public_site import DIESEL_SERVICE_CALL  # noqa: E402
from app.routes.live import phoenix_label  # noqa: E402

weekday_at = base.weekday_at


def the_weekday_after(start: datetime) -> datetime:
    """The next weekday after start, same time. weekday_at(11, days=8) lands on the same Monday as weekday_at(11)
    when the tests run on a Saturday or Sunday, so the second booking would clash with the first."""
    start += timedelta(days=1)
    while start.weekday() > 4:
        start += timedelta(days=1)
    return start
BATTERY, ZONE_FEE = 40, 5  # from the made-up price list in public_booking_postgres
EVERYTHING = (Customer, Vehicle, RepairOrder, Appointment, ServiceLead, DispatchItem)


class WebsiteOutcomes(unittest.TestCase):
    setUpClass = base.PublicBooking.__dict__['setUpClass']
    setUp = base.PublicBooking.setUp
    tearDown = base.PublicBooking.tearDown
    slot = base.PublicBooking.slot
    form = staticmethod(base.PublicBooking.form)

    def mobile(self, slot_id, **changes):
        return self.form(slot_id, **{'service': 'battery-charging', 'where': 'mobile', 'zip': '85000',
                                     'street': '100 Test St', **changes})

    def book(self, data):
        response = self.client.post('/site/book', data=data, follow_redirects=False)
        self.assertEqual(response.status_code, 303, re.findall(r'class="[^"]*(?:error|alert)[^"]*"[^>]*>([^<]+)', response.text))
        return self.client.get('/site/book/received').text

    def counts(self):
        with SessionLocal() as db:
            return {model.__name__: db.query(model).count() for model in EVERYTHING}

    def the_job(self):
        with SessionLocal() as db:
            appointment = db.query(Appointment).one()
            order = db.get(RepairOrder, appointment.repair_order_id)
            return appointment, order, order.customer, order.vehicle

    # Price shown is price charged

    def test_diesel_visit_charges_the_175_diesel_call_not_the_distance_fee(self):
        received = self.book(self.mobile(self.slot(weekday_at(12)), diesel='yes'))
        appointment, order, _, _ = self.the_job()
        self.assertEqual(float(appointment.booked_value), BATTERY + DIESEL_SERVICE_CALL)  # $40 + $175
        self.assertIn('Diesel vehicle: $175.00 diesel service call.', order.concern)
        self.assertIn(f'Total shown: ${BATTERY + DIESEL_SERVICE_CALL:,.2f}.', order.concern)
        self.assertNotIn(f'${ZONE_FEE:.2f}', order.concern)  # the distance fee is replaced, not added on top
        self.assertIn('$175.00', received)  # the customer saw the same call fee the job carries
        self.assertEqual(appointment.travel_before_minutes, 30)  # still drives the ZIP code's distance

    def test_the_same_visit_for_a_gas_car_pays_the_distance_fee(self):
        self.book(self.mobile(self.slot(weekday_at(12))))
        appointment, order, _, _ = self.the_job()
        self.assertEqual(float(appointment.booked_value), BATTERY + ZONE_FEE)
        self.assertNotIn('diesel', order.concern.lower())

    def test_diesel_at_the_shop_adds_no_call_fee(self):
        # The diesel choice only exists for visits; ticking it for a shop booking must not add $175.
        self.book(self.form(self.slot(weekday_at(11)), service='battery-charging', diesel='yes'))
        appointment, order, _, _ = self.the_job()
        self.assertEqual(float(appointment.booked_value), BATTERY)
        self.assertNotIn('service call', order.concern)

    def test_the_job_total_equals_the_price_the_page_offered(self):
        page = self.client.get('/site/book?service=battery-charging&where=mobile&zip=85000&diesel=yes').text
        self.assertIn('$175', page)
        self.book(self.mobile(self.slot(weekday_at(12)), diesel='yes'))
        appointment, _, _, _ = self.the_job()
        self.assertEqual(float(appointment.booked_value), 215)

    # Lands where they put it

    def test_booking_lands_on_the_picked_time_for_the_person_and_car_typed(self):
        start = weekday_at(14)
        self.slot(weekday_at(11))  # another open time the same week, which must not be the one booked
        picked = self.slot(start)
        received = self.book(self.form(picked, first_name='Dana', last_name='Testcase', phone='602-555-0123',
                                       year='2011', make='Toyota', model='Tacoma'))
        appointment, order, customer, vehicle = self.the_job()
        self.assertEqual(appointment.starts_at, start.astimezone(timezone.utc))
        self.assertEqual(appointment.ends_at - appointment.starts_at, timedelta(minutes=60))
        self.assertEqual((customer.first_name, customer.last_name), ('Dana', 'Testcase'))
        self.assertIn('5550123', ''.join(ch for ch in customer.phone if ch.isdigit()))
        self.assertEqual((vehicle.year, vehicle.make, vehicle.model), (2011, 'Toyota', 'Tacoma'))
        self.assertEqual(vehicle.customer_id, customer.id)  # the car belongs to the person who booked it
        label = phoenix_label(start)
        self.assertIn(label, order.concern)       # the job says the same day and time
        self.assertIn(label, received)            # and so does the customer's confirmation
        # the calendar file the customer downloads starts at the same moment
        ics = self.client.get(f'/status/{order.public_token}/visit.ics').text
        self.assertIn(start.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ'), ics)

    def test_status_lookup_shows_the_same_time_that_was_booked(self):
        start = weekday_at(15)
        self.book(self.form(self.slot(start)))
        _, order, _, _ = self.the_job()
        found = self.client.post('/site/status', data={'reference': f'WEB-{order.id}', 'phone': '602-555-0177'},
                                 follow_redirects=False)
        self.assertIn(phoenix_label(start), self.client.get(found.headers['location']).text)

    def test_a_returning_customer_is_not_made_twice(self):
        self.book(self.form(self.slot(weekday_at(11))))
        self.client.cookies.clear()
        self.book(self.form(self.slot(the_weekday_after(weekday_at(11)))))
        counts = self.counts()
        self.assertEqual((counts['Customer'], counts['Vehicle'], counts['Appointment'], counts['RepairOrder']),
                         (1, 1, 2, 2))

    def test_a_returning_customer_with_a_different_car_gets_that_car_added(self):
        self.book(self.form(self.slot(weekday_at(11))))
        self.client.cookies.clear()
        self.book(self.form(self.slot(the_weekday_after(weekday_at(11))), year='2019', make='Honda', model='Civic'))
        counts = self.counts()
        self.assertEqual((counts['Customer'], counts['Vehicle']), (1, 2))

    def test_someone_else_with_the_same_phone_is_not_merged_into_the_customer(self):
        self.book(self.form(self.slot(weekday_at(11))))
        self.client.cookies.clear()
        self.book(self.form(self.slot(the_weekday_after(weekday_at(11))), last_name='Stranger'))
        counts = self.counts()
        self.assertEqual((counts['Customer'], counts['Vehicle']), (2, 2))  # no peeking at another person's car

    # Refused or abandoned leaves nothing behind

    def test_just_looking_at_the_booking_pages_creates_nothing(self):
        self.slot(weekday_at(11))
        for path in ('/site/book', '/site/book?service=diagnostic', '/site/book?service=battery-charging&where=mobile&zip=85000',
                     '/site/book?service=battery-charging&where=mobile&zip=85000&diesel=yes', '/site/pricing'):
            self.assertEqual(self.client.get(path).status_code, 200, path)
        self.assertEqual(set(self.counts().values()), {0})

    def test_every_refused_booking_leaves_no_customer_car_job_or_lead(self):
        open_time = self.slot(weekday_at(11))
        past = self.slot(datetime.now(base.ZoneInfo('America/Phoenix')) - timedelta(days=1))
        refused = {
            'no street for a visit': (self.mobile(open_time, street=''), 422),
            'ZIP code we do not serve': (self.mobile(open_time, zip='99999'), 422),
            'service with no final price': (self.form(open_time, service='ac-check'), 422),
            'no time picked': (self.form(''), 422),
            'bad phone number': (self.form(open_time, phone='123'), 422),
            'no name': (self.form(open_time, first_name='', last_name=''), 422),
            'no car': (self.form(open_time, make='', model=''), 422),
            'a time that has passed': (self.form(past), 409),
            'a time that does not exist': (self.form('999999'), 409),
        }
        for why, (data, status) in refused.items():
            response = self.client.post('/site/book', data=data)
            self.assertEqual(response.status_code, status, why)
            self.assertEqual(set(self.counts().values()), {0}, why)
        # the refused time is still free for the next person
        self.assertIn(f'value="{open_time}"', self.client.get('/site/book?service=diagnostic').text)

    def test_a_spam_bot_gets_a_thank_you_page_and_nothing_is_saved(self):
        response = self.client.post('/site/book', data=self.form(self.slot(weekday_at(11)), company='Bot LLC'),
                                    follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(set(self.counts().values()), {0})

    def test_losing_a_time_to_someone_else_leaves_only_their_booking(self):
        start = weekday_at(11)
        slot_id = self.slot(start)
        self.book(self.form(slot_id))
        before = self.counts()
        late = self.client.post('/site/book', data=self.form(slot_id, first_name='Late', last_name='Comer',
                                                             phone='602-555-0188', make='Honda', model='Civic'))
        self.assertEqual(late.status_code, 409)
        self.assertEqual(self.counts(), before)  # the second person isn't saved without a booking
        with SessionLocal() as db:
            self.assertEqual(db.query(Customer).filter_by(last_name='Comer').count(), 0)


if __name__ == '__main__':
    unittest.main()
