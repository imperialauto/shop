"""Public online booking against a disposable local PostgreSQL database. Made-up data only."""
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from sqlalchemy.engine import make_url

url = make_url(os.environ['TEST_DATABASE_URL'])
assert url.host in ('localhost', '127.0.0.1') and url.database == 'appointment_test'
os.environ['DATABASE_URL'] = str(url.render_as_string(hide_password=False))
os.environ['APP_READ_ONLY'] = 'false'
os.environ['SECRET_KEY'] = 'test-only-secret'
os.environ['PUBLIC_FORMS_ENABLED'] = 'true'
os.environ['SERVICE_LEADS_ENABLED'] = 'true'
os.environ['SHOP_HOURS_JSON'] = '{"0":["10:00","18:00"],"1":["10:00","18:00"],"2":["10:00","18:00"],"3":["10:00","18:00"],"4":["10:00","18:00"]}'
os.environ.pop('PUBLIC_BOOKING_SERVICES', None)
os.environ['PUBLIC_SERVICE_CATALOG'] = json.dumps({
    'diagnostic': {'price': 10, 'minutes': 60}, 'oil-service': {'price': 20, 'minutes': 60},
    'pre-purchase': {'price': 30, 'price_type': 'starting', 'minutes': 90, 'mobile': True},  # shop only all the same
    'battery-charging': {'price': 40, 'minutes': 30, 'mobile': True},
    'brake-pads-rotors': {'tiers': {'sedan': 300, 'suv': 350, 'pickup': 400}, 'minutes': 120}})
os.environ['PUBLIC_MOBILE_ZONES'] = json.dumps({'85000': {'fee': 5, 'travel_minutes': 30}})
from zoneinfo import ZoneInfo
from fastapi.testclient import TestClient
from sqlalchemy import text
from app.main import app
from app.database import Base, engine, SessionLocal
from app.models import Communication, Customer, RepairOrder, User, Vehicle
from app.appointment_model import Appointment, BookingSlot
from app.auth import hash_password
from app.lead_model import ServiceLead, ServiceLeadAudit
from app.routes import public_site as public_routes
from app import business_settings

MIGRATIONS = ('migrations/20261031_appointments.sql', 'migrations/20261102_live_overlay.sql', 'migrations/20261102_dispatcher.sql',
              'migrations/20261102_dispatch_draft.sql', 'migrations/20261102_dispatch_contact.sql', 'migrations/20261103_dispatch_call.sql',
              'migrations/20261106_service_leads.sql', 'migrations/20261129_shops.sql', 'migrations/20261130_shops_public.sql')
MIGRATED = ('appointments', 'booking_slots', 'dispatch_items', 'dispatch_events', 'dispatch_policies', 'dispatch_audit', 'dispatch_outbound', 'dispatch_sync', 'service_leads', 'service_lead_audit')


def weekday_at(hour: int, days: int = 7) -> datetime:
    start = (datetime.now(ZoneInfo('America/Phoenix')) + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
    while start.weekday() > 4:
        start += timedelta(days=1)
    return start


class PublicBooking(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine, tables=[t for t in Base.metadata.sorted_tables if t.name not in MIGRATED])
        with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
            for path in MIGRATIONS:
                conn.execute(text(Path(path).read_text()))
        with SessionLocal() as db:
            db.add(User(username='fixture', password_hash=hash_password('fixture-pass'), role='owner'))
            db.commit()

    def setUp(self):
        # Run ONLY against the disposable CI database validated at module load.
        # Website requests create dispatch items that reference vehicles; an
        # ORM delete sequence can race with those app writes and leave a FK
        # reference behind. Clear all dependent fixture rows atomically rather
        # than weakening or dropping the real database constraints.
        assert url.host in ('localhost', '127.0.0.1') and url.database == 'appointment_test'
        with engine.begin() as conn:
            conn.execute(text(
                'TRUNCATE TABLE dispatch_items, dispatch_events, dispatch_audit, '
                'dispatch_outbound, appointments, booking_slots, repair_orders, '
                'vehicles, customers RESTART IDENTITY CASCADE'
            ))
        public_routes.limiter.seen.clear()
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()

    def slot(self, start: datetime, minutes: int = 60, resource: str = 'bay-1', removed: bool = False) -> int:
        with SessionLocal() as db:
            item = BookingSlot(resource_id=resource, starts_at=start.astimezone(timezone.utc),
                               ends_at=(start + timedelta(minutes=minutes)).astimezone(timezone.utc),
                               removed_at=datetime.now(timezone.utc) if removed else None)
            db.add(item); db.commit()
            return item.id

    @staticmethod
    def form(slot_id, **changes):
        data = {'service': 'diagnostic', 'slot_id': str(slot_id), 'first_name': 'Testy', 'last_name': 'Sampleton',
                'phone': '602-555-0177', 'email': '', 'contact_method': 'text', 'year': '2016', 'make': 'Ford',
                'model': 'Focus', 'vin': '', 'mileage': '98000', 'notes': 'Made-up test: shudders from a stop.'}
        return {**data, **changes}

    def count(self, model):
        with SessionLocal() as db:
            return db.query(model).count()

    def test_booking_is_confirmed_on_screen_with_no_message(self):
        start = weekday_at(11)
        slot_id = self.slot(start)
        page = self.client.get('/site/book?service=diagnostic')
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'value="{slot_id}"', page.text)

        response = self.client.post('/site/book', data=self.form(slot_id), follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        received = self.client.get('/site/book/received')
        self.assertIn('Basic in-shop diagnostic screening', received.text)
        self.assertIn('booked', received.text)
        self.assertIn('/status/', received.text)
        self.assertIn('Your reference', received.text)
        self.assertIn('visit.ics', received.text)
        # The same booking sent again (double tap or resend) returns the first reference.
        again = self.client.post('/site/book', data=self.form(slot_id), follow_redirects=False)
        self.assertEqual(again.status_code, 303, again.text)
        with SessionLocal() as db:
            self.assertEqual(db.query(Appointment).count(), 1)

        with SessionLocal() as db:
            appointment = db.query(Appointment).one()
            self.assertEqual(appointment.status, 'confirmed')
            lead = db.query(ServiceLead).one()
            self.assertEqual((lead.source, lead.status, lead.appointment_id),
                             ('website', 'booked', appointment.id))
            self.assertEqual(lead.closure_evidence_ref, f'appointment:{appointment.id}')
            self.assertEqual(float(appointment.booked_value), 10)
            self.assertEqual(appointment.location, 'shop')
            self.assertEqual(appointment.resource_id, 'bay-1')
            self.assertEqual(appointment.starts_at, start.astimezone(timezone.utc))
            self.assertEqual(appointment.buffer_after_minutes, 60)
            order = db.get(RepairOrder, appointment.repair_order_id)
            self.assertEqual(order.status, 'intake')
            self.assertTrue(order.concern.startswith('Online booking: Basic in-shop diagnostic screening on '))
            self.assertIn('Made-up test: shudders from a stop.', order.concern)
            self.assertEqual(order.customer.last_name, 'Sampleton')
            self.assertEqual(db.query(Communication).count(), 0)

        # The time leaves the public list and the staff calendar shows the booking to confirm.
        self.assertNotIn(f'value="{slot_id}"', self.client.get('/site/book?service=diagnostic').text)
        self.client.post('/login', data={'username': 'fixture', 'password': 'fixture-pass'})
        listed = self.client.get('/appointments/').json()
        self.assertEqual([a['status'] for a in listed], ['confirmed'])

    def test_estimate_tentative_confirmation_and_cancellation(self):
        data = {**self.form(0), 'where': 'shop', 'description': 'Synthetic intermittent brake noise.'}
        response = self.client.post('/site/estimate', data=data, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        with SessionLocal() as db:
            website = db.query(ServiceLead).one()
            order_id = website.repair_order_id
            self.assertEqual(website.status, 'estimate_needed')
            # A Quo inquiry can concern another service even for the same customer and vehicle.
            db.add(ServiceLead(source='quo', external_thread_id='CNsynthetic', status='new',
                               customer_id=website.customer_id, vehicle_id=website.vehicle_id,
                               customer_phone='+16025550177'))
            db.commit()
        self.client.post('/login', data={'username': 'fixture', 'password': 'fixture-pass'})
        start = weekday_at(11)
        result = self.client.post('/appointments/', json={
            'repair_order_id': order_id, 'resource_id': 'bay-1',
            'starts_at': start.isoformat(), 'ends_at': (start + timedelta(hours=1)).isoformat(),
        })
        self.assertEqual(result.status_code, 201, result.text)
        appointment_id = result.json()['id']
        with SessionLocal() as db:
            self.assertEqual(db.query(ServiceLead).filter_by(source='website').one().status, 'estimate_needed')
        self.assertEqual(self.client.post(f'/appointments/{appointment_id}/confirm').status_code, 200)
        with SessionLocal() as db:
            lead = db.query(ServiceLead).filter_by(source='website').one()
            self.assertEqual((lead.status, lead.appointment_id), ('booked', appointment_id))
            self.assertEqual(db.query(ServiceLead).filter_by(source='quo').one().status, 'new')
        self.assertEqual(self.client.post(f'/appointments/{appointment_id}/cancel').status_code, 200)
        with SessionLocal() as db:
            lead = db.query(ServiceLead).filter_by(source='website').one()
            self.assertEqual((lead.status, lead.appointment_id, lead.resolved_at), ('scheduling', None, None))
            self.assertEqual([audit.action for audit in db.query(ServiceLeadAudit).order_by(ServiceLeadAudit.id)],
                             ['lead_opened', 'booked', 'booking_cancelled'])
            self.assertEqual(db.query(Communication).count(), 0)

    def test_website_leads_remain_feature_gated(self):
        with patch.dict(os.environ, {'SERVICE_LEADS_ENABLED': 'false'}):
            result = self.client.post('/site/book', data=self.form(self.slot(weekday_at(11))), follow_redirects=False)
        self.assertEqual(result.status_code, 303, result.text)
        self.assertEqual(self.count(Appointment), 1)
        self.assertEqual(self.count(ServiceLead), 0)

    def test_taken_removed_or_too_soon_times_are_refused(self):
        start = weekday_at(11)
        slot_id = self.slot(start)
        self.slot(weekday_at(16))  # another open time, so the form is offered again
        self.assertEqual(self.client.post('/site/book', data=self.form(slot_id), follow_redirects=False).status_code, 303)
        again = self.client.post('/site/book', data=self.form(slot_id, last_name='Other', phone='602-555-0188'))
        self.assertEqual(again.status_code, 409)
        self.assertIn('just taken', again.text)
        self.assertIn('Other', again.text)  # their details are kept for the next try

        removed = self.slot(weekday_at(14), removed=True)
        self.assertEqual(self.client.post('/site/book', data=self.form(removed)).status_code, 409)

        soon = self.slot(datetime.now(ZoneInfo('America/Phoenix')) + timedelta(minutes=30))
        self.assertNotIn(f'value="{soon}"', self.client.get('/site/book?service=diagnostic').text)
        self.assertEqual(self.client.post('/site/book', data=self.form(soon)).status_code, 409)

        self.assertEqual(self.client.post('/site/book', data=self.form(999999)).status_code, 409)
        self.assertEqual((self.count(Appointment), self.count(RepairOrder), self.count(Customer)), (1, 1, 1))

    def test_linked_calendar_events_block_online_times(self):
        from unittest.mock import patch
        from app import calendar_feed
        first = weekday_at(11)
        clash, clear = self.slot(first), self.slot(first + timedelta(hours=3))
        busy = [{"start": (first + timedelta(minutes=30)).astimezone(timezone.utc), "end": (first + timedelta(minutes=45)).astimezone(timezone.utc),
                 "allDay": False, "title": "Made-up phone booking", "location": ""},
                {"start": (first + timedelta(hours=3)).astimezone(timezone.utc), "end": (first + timedelta(hours=27)).astimezone(timezone.utc),
                 "allDay": True, "title": "Made-up birthday", "location": ""}]
        with patch.object(calendar_feed, "feed_urls", return_value=["https://calendar.invalid/x.ics"]), \
             patch.object(calendar_feed, "upcoming", return_value=busy):
            page = self.client.get('/site/book?service=diagnostic').text
            self.assertNotIn(f'value="{clash}"', page)
            self.assertIn(f'value="{clear}"', page)  # all-day entries don't block
            self.assertEqual(self.client.post('/site/book', data=self.form(clash)).status_code, 409)
        self.assertEqual(self.count(Appointment), 0)

    def test_unreadable_linked_calendar_offers_no_times(self):
        from unittest.mock import patch
        from app import calendar_feed
        slot_id = self.slot(weekday_at(11))
        with patch.object(calendar_feed, "feed_urls", return_value=["https://calendar.invalid/x.ics"]), \
             patch.object(calendar_feed, "upcoming", return_value=None):
            page = self.client.get('/site/book?service=diagnostic')
            self.assertNotIn(f'value="{slot_id}"', page.text)
            self.assertNotEqual(self.client.post('/site/book', data=self.form(slot_id), follow_redirects=False).status_code, 303)
        self.assertEqual(self.count(Appointment), 0)

    def test_dead_ends_offer_an_online_request_not_a_call(self):
        """#109: with forms on, no free times or an unreadable calendar leads to an online request, never 'call us'."""
        from unittest.mock import patch
        from app import calendar_feed
        def alert_text(page, marker):
            start = page.index(marker)
            return page[start:page.index('</p>', start)]
        no_times = self.client.get('/site/book?service=diagnostic').text  # no slots published, no shop-hours times
        self.assertIn('id="no-times"', no_times)
        self.assertIn('/site/estimate?about=diagnostic', alert_text(no_times, 'id="no-times"'))
        self.assertNotIn('tel:', alert_text(no_times, 'id="no-times"'))
        self.slot(weekday_at(11))
        with patch.object(calendar_feed, 'feed_urls', return_value=['https://calendar.invalid/x.ics']), \
             patch.object(calendar_feed, 'upcoming', return_value=None):
            down = self.client.get('/site/book?service=diagnostic').text
        notice = alert_text(down, 'Online times are not available right now')
        self.assertIn('/site/estimate?about=diagnostic', notice)
        self.assertNotIn('tel:', notice)
        request_page = self.client.get('/site/estimate?about=diagnostic')
        self.assertEqual(request_page.status_code, 200)
        self.assertIn('<form', request_page.text)
        self.assertIn("I&#39;d like to book", request_page.text)  # the chosen service carries into the request
        self.assertEqual(self.count(Appointment), 0)

    def test_buffer_after_existing_booking_is_respected(self):
        first = weekday_at(11)
        booked = self.slot(first)
        inside_buffer = self.slot(first + timedelta(minutes=90))  # bay-1 is blocked until 1 PM
        other_bay = self.slot(first + timedelta(minutes=90), resource='bay-2')
        later = self.slot(first + timedelta(hours=3))
        self.assertEqual(self.client.post('/site/book', data=self.form(booked), follow_redirects=False).status_code, 303)
        page = self.client.get('/site/book?service=diagnostic').text
        self.assertIn(f'value="{other_bay}"', page)
        self.assertIn(f'value="{later}"', page)
        self.assertNotIn(f'value="{inside_buffer}"', page)
        self.assertEqual(self.client.post('/site/book', data=self.form(inside_buffer, phone='602-555-0199')).status_code, 409)
        self.assertEqual(self.client.post('/site/book', data=self.form(other_bay, phone='602-555-0199'), follow_redirects=False).status_code, 303)

    def test_ninety_minute_service_reserves_ninety_plus_buffer(self):
        first = weekday_at(11)
        booked = self.slot(first)  # staff slots are 60 minutes, the service is 90
        inside = self.slot(first + timedelta(minutes=120))  # ends 12:30, buffer to 1:30
        after = self.slot(first + timedelta(minutes=150))
        response = self.client.post('/site/book', data=self.form(booked, service='pre-purchase'), follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        with SessionLocal() as db:
            item = db.query(Appointment).one()
            self.assertEqual(item.ends_at - item.starts_at, timedelta(minutes=90))
            self.assertEqual(item.buffer_after_minutes, 60)
        page = self.client.get('/site/book?service=diagnostic').text
        self.assertNotIn(f'value="{inside}"', page)
        self.assertIn(f'value="{after}"', page)

    def test_long_service_is_not_offered_when_it_would_run_into_the_next_booking(self):
        first = weekday_at(11)
        short_gap = self.slot(first)
        self.slot(first + timedelta(minutes=120))
        self.assertEqual(self.client.post('/site/book', data=self.form(short_gap + 1), follow_redirects=False).status_code, 303)
        page = self.client.get('/site/book?service=pre-purchase').text
        self.assertNotIn(f'value="{short_gap}"', page)  # 90 minutes plus an hour runs into 1 PM
        self.assertEqual(self.client.post('/site/book', data=self.form(short_gap, service='pre-purchase', phone='602-555-0199')).status_code, 409)

    def test_service_and_buffer_must_end_by_closing(self):
        late = self.slot(weekday_at(16))  # closes at 6: 60 plus 60 fits, 90 plus 60 does not
        self.assertNotIn(f'value="{late}"', self.client.get('/site/book?service=pre-purchase').text)
        self.assertIn(f'value="{late}"', self.client.get('/site/book?service=diagnostic').text)
        self.assertEqual(self.client.post('/site/book', data=self.form(late, service='pre-purchase')).status_code, 409)

    def test_mobile_booking_adds_fee_and_travel_both_ways(self):
        first = weekday_at(12)
        slot_id = self.slot(first)
        form = self.form(slot_id, service='battery-charging', where='mobile', zip='85000', street='100 Test St')
        page = self.client.get('/site/book?service=battery-charging&where=mobile&zip=85000').text
        self.assertIn('$5.00', page)
        self.assertIn(f'value="{slot_id}"', page)
        self.assertEqual(self.client.post('/site/book', data=form, follow_redirects=False).status_code, 303, 'mobile')
        with SessionLocal() as db:
            item = db.query(Appointment).one()
            # Drive out before; drive back plus 30 minutes of admin and cleanup after.
            self.assertEqual((item.location, item.travel_before_minutes, item.buffer_after_minutes, float(item.booked_value)), ('mobile', 30, 60, 45))
            # A mobile visit is a request until the owner confirms it.
            self.assertEqual(item.status, 'tentative')
            self.assertEqual(item.ends_at - item.starts_at, timedelta(minutes=30))
            self.assertIn('100 Test St', db.get(RepairOrder, item.repair_order_id).concern)

    def staff_job(self, start: datetime, minutes: int = 60, resource: str = 'bay 1', location: str = 'shop',
                  travel: int = 0, buffer: int = 0, status: str = 'confirmed') -> int:
        """A job booked on the dashboard, saved the way staff save it ("bay 1")."""
        with SessionLocal() as db:
            customer = Customer(first_name='TEST', last_name='STAFF')
            db.add(customer); db.flush()
            vehicle = Vehicle(customer_id=customer.id, make='TEST', model='ONLY')
            db.add(vehicle); db.flush()
            order = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, public_token=f'staff-{start.timestamp()}-{resource}')
            db.add(order); db.flush()
            item = Appointment(repair_order_id=order.id, resource_id=resource, starts_at=start.astimezone(timezone.utc),
                               ends_at=(start + timedelta(minutes=minutes)).astimezone(timezone.utc), status=status,
                               location=location, travel_before_minutes=travel, buffer_after_minutes=buffer)
            db.add(item); db.commit()
            return item.id

    def mobile_form(self, slot_id, **changes):
        return self.form(slot_id, service='battery-charging', where='mobile', zip='85000', street='100 Test St', **changes)

    def test_tiered_mobile_service_shows_the_zone_fee_before_vehicle_type(self):
        self.slot(weekday_at(12), minutes=120)
        catalog = json.loads(os.environ['PUBLIC_SERVICE_CATALOG'])
        catalog['brake-pads-rotors']['mobile'] = True
        with patch.dict(os.environ, {'PUBLIC_SERVICE_CATALOG': json.dumps(catalog)}):
            business_settings.clear_cache()
            page = self.client.get('/site/book?service=brake-pads-rotors&where=mobile&zip=85000').text
        business_settings.clear_cache()
        self.assertIn('Mobile service fee: $5.00, added to the price for your vehicle.', page)
        self.assertNotIn('to be confirmed', page)

    def test_found_us_and_referrer_are_kept_on_the_job(self):
        slot_id = self.slot(weekday_at(11))
        page = self.client.get('/site/book?service=diagnostic&utm_source=meta').text
        self.assertIn('How did you find us?', page)
        self.assertIn('Who referred you?', page)
        self.assertEqual(self.client.post('/site/book', data=self.form(slot_id, found_us='Friend or family', utm_source='meta',
                                                                      referred_by='Maria Lopez 602-555-0101'),
                                          follow_redirects=False).status_code, 303)
        with SessionLocal() as db:
            concern = db.query(RepairOrder).one().concern
        self.assertIn('Found us: Friend or family; link tag meta.', concern)
        self.assertIn('Referred by: Maria Lopez 602-555-0101.', concern)

    def test_free_battery_test_is_free_at_the_shop_and_37_50_plus_the_fee_at_your_location(self):
        catalog = json.loads(os.environ['PUBLIC_SERVICE_CATALOG'])
        catalog['battery-charging']['price'] = 0
        with patch.dict(os.environ, {'PUBLIC_SERVICE_CATALOG': json.dumps(catalog)}):
            business_settings.clear_cache()
            shop = self.client.get('/site/book?service=battery-charging').text
            mobile = self.client.get('/site/book?service=battery-charging&where=mobile&zip=85000').text
        business_settings.clear_cache()
        self.assertIn('Free at the shop, $37.50 at your location', shop)
        self.assertIn('at your location: $37.50. Mobile service fee: $5.00. Total: $42.50.', mobile)

    def test_dashboard_jobs_block_online_times(self):
        start = weekday_at(11)
        inside = self.slot(start + timedelta(minutes=30))
        after = self.slot(start + timedelta(hours=3))
        self.staff_job(start, minutes=120, resource='bay 1', buffer=30)  # dashboard spelling of bay-1
        page = self.client.get('/site/book?service=diagnostic').text
        self.assertNotIn(f'value="{inside}"', page)
        self.assertIn(f'value="{after}"', page)
        self.assertEqual(self.client.post('/site/book', data=self.form(inside)).status_code, 409)
        self.assertEqual(self.count(Appointment), 1)

    def test_a_mobile_job_blocks_shop_times_in_every_bay(self):
        start = weekday_at(12)
        shop_time = self.slot(start)
        other_bay = self.slot(start, resource='bay-2')
        self.staff_job(start, resource='bay 3', location='mobile', travel=30, buffer=60)
        page = self.client.get('/site/book?service=diagnostic').text
        self.assertNotIn(f'value="{shop_time}"', page)
        self.assertNotIn(f'value="{other_bay}"', page)

    def test_a_shop_job_in_any_bay_blocks_mobile_times(self):
        start = weekday_at(12)
        mobile_time = self.slot(start)
        self.staff_job(start, resource='bay 2')
        page = self.client.get('/site/book?service=battery-charging&where=mobile&zip=85000').text
        self.assertNotIn(f'value="{mobile_time}"', page)
        self.assertEqual(self.client.post('/site/book', data=self.mobile_form(mobile_time)).status_code, 409)
        # A shop visit in bay 1 is still fine next to the bay 2 job.
        self.assertIn(f'value="{mobile_time}"', self.client.get('/site/book?service=diagnostic').text)

    def test_two_mobile_visits_leave_drive_admin_and_drive_between(self):
        first = weekday_at(10)  # 30 minute visit, 10:00 to 10:30
        first_id = self.slot(first)
        # 10:30 + 30 back + 30 admin = 11:30, then 30 out: the next visit can start at 12:00, not before.
        too_soon = self.slot(first + timedelta(minutes=105))
        on_time = self.slot(first + timedelta(minutes=120))
        self.assertEqual(self.client.post('/site/book', data=self.mobile_form(first_id), follow_redirects=False).status_code, 303)
        page = self.client.get('/site/book?service=battery-charging&where=mobile&zip=85000').text
        self.assertNotIn(f'value="{too_soon}"', page)
        self.assertIn(f'value="{on_time}"', page)

    def test_mobile_visits_stop_at_two_a_day_and_start_by_three(self):
        day = weekday_at(10)
        late = self.slot(day.replace(hour=15, minute=30))
        self.assertNotIn(f'value="{late}"', self.client.get('/site/book?service=battery-charging&where=mobile&zip=85000').text)
        self.assertIn(f'value="{late}"', self.client.get('/site/book?service=battery-charging').text)  # shop is fine
        self.staff_job(day, location='mobile', travel=30, buffer=60, status='tentative')
        self.staff_job(day + timedelta(hours=2), location='mobile', travel=30, buffer=60)  # blocked to 1:30
        third = self.slot(day + timedelta(hours=4, minutes=30))  # 2:30: clear of both, but the day has its two
        page = self.client.get('/site/book?service=battery-charging&where=mobile&zip=85000').text
        self.assertNotIn(f'value="{third}"', page)
        self.assertEqual(self.client.post('/site/book', data=self.mobile_form(third)).status_code, 409)

    def test_pre_purchase_is_shop_only(self):
        # A/C is shop only too (see test_mobile_booking_rules); here it has no price, so it can't be booked at all.
        slot_id = self.slot(weekday_at(12))
        for service in ('pre-purchase',):
            page = self.client.get(f'/site/book?service={service}&where=mobile&zip=85000').text
            self.assertNotIn('At my location', page, service)
            response = self.client.post('/site/book', data=self.form(slot_id, service=service, where='mobile', zip='85000', street='100 Test St'))
            self.assertEqual(response.status_code, 422, service)
        self.assertEqual(self.count(Appointment), 0)

    def test_mobile_booking_shows_a_request_not_a_confirmation(self):
        slot_id = self.slot(weekday_at(12))
        self.assertEqual(self.client.post('/site/book', data=self.mobile_form(slot_id), follow_redirects=False).status_code, 303)
        page = self.client.get('/site/book/received').text
        self.assertIn('We have your request', page)
        self.assertIn('confirm it before we head out', page)
        self.assertNotIn('Confirmed:', page)

    def test_mobile_needs_a_served_zip_and_a_mobile_service(self):
        slot_id = self.slot(weekday_at(12))
        self.assertIn('send an estimate request', self.client.get('/site/book?service=battery-charging&where=mobile&zip=99999').text)
        for changes in ({'service': 'battery-charging', 'zip': '99999'}, {'service': 'diagnostic', 'zip': '85000'}):
            response = self.client.post('/site/book', data=self.form(slot_id, where='mobile', street='100 Test St', **{k: v for k, v in changes.items() if k != 'service'}, service=changes['service']))
            self.assertEqual(response.status_code, 422)
        self.assertEqual(self.count(Appointment), 0)

    def test_status_lookup_needs_reference_and_phone(self):
        slot_id = self.slot(weekday_at(11))
        self.client.post('/site/book', data=self.form(slot_id), follow_redirects=False)
        with SessionLocal() as db:
            order = db.query(RepairOrder).one()
            ref, token = f'WEB-{order.id}', order.public_token
        found = self.client.post('/site/status', data={'reference': ref, 'phone': '602-555-0177'}, follow_redirects=False)
        # The lookup opens a view-only page; the private approval link stays in the customer's texts.
        self.assertEqual(found.headers['location'], '/site/status/view')
        view = self.client.get(found.headers['location'], follow_redirects=False)
        self.assertEqual(view.status_code, 200)
        self.assertIn(ref, view.text)
        self.assertNotIn(token, view.text)
        self.assertEqual(self.client.post('/site/status', data={'reference': ref, 'phone': '602-555-0100'}).status_code, 404)

    def test_service_without_a_final_price_cannot_be_booked(self):
        slot_id = self.slot(weekday_at(11))
        page = self.client.get('/site/book').text
        # Offered as an online request, never as a bookable time and never as "call us".
        self.assertIn('/site/estimate?about=ac-check', page)
        self.assertNotIn('/site/book?service=ac-check', page)
        self.assertIn('Price on request', self.client.get('/site/pricing').text)
        request = self.client.get('/site/estimate?about=ac-check').text
        self.assertIn("I&#39;d like to book: A/C performance check.", request)
        self.assertEqual(self.client.post('/site/book', data=self.form(slot_id, service='ac-check')).status_code, 422)

    def saturday_slot(self):
        start = weekday_at(12)
        while start.weekday() != 5:
            start += timedelta(days=1)
        return start

    def test_saturday_books_when_service_and_buffer_fit(self):
        hours = '{"0":["10:00","18:00"],"1":["10:00","18:00"],"2":["10:00","18:00"],"3":["10:00","18:00"],"4":["10:00","18:00"],"5":["12:00","17:00"]}'
        day = self.saturday_slot()
        with patch.dict(os.environ, {'SHOP_HOURS_JSON': hours}):
            fits = self.slot(day)
            late = self.slot(day.replace(hour=15))  # 90 minutes plus an hour ends at 5:30
            page = self.client.get('/site/book?service=pre-purchase').text
            self.assertIn(f'value="{fits}"', page)
            self.assertNotIn(f'value="{late}"', page)
            self.assertEqual(self.client.post('/site/book', data=self.form(fits, service='pre-purchase'), follow_redirects=False).status_code, 303)
            self.assertEqual(self.client.post('/site/book', data=self.form(late, service='pre-purchase', phone='602-555-0199')).status_code, 409)
        self.assertEqual(self.count(Appointment), 1)

    def test_preview_books_without_any_price(self):
        slot_id = self.slot(weekday_at(11))
        with patch.dict(os.environ, {'PUBLIC_PREVIEW_MODE': 'true', 'RAILWAY_ENVIRONMENT_NAME': 'preview', 'RAILWAY_PROJECT_ID': 'other',
                                     'PUBLIC_SERVICE_CATALOG': '{}'}):
            page = self.client.get('/site/book?service=ac-check').text
            self.assertIn('Price coming soon', page)
            self.assertNotIn('$', page.split('footer')[0])
            self.assertEqual(self.client.post('/site/book', data=self.form(slot_id, service='ac-check'), follow_redirects=False).status_code, 303)
        with SessionLocal() as db:
            self.assertEqual(float(db.query(Appointment).one().booked_value), 0)

    def test_preview_switch_cannot_work_in_production(self):
        with patch.dict(os.environ, {'PUBLIC_PREVIEW_MODE': 'true', 'RAILWAY_ENVIRONMENT_NAME': 'production'}):
            self.assertNotIn('/site/book?service=ac-check', self.client.get('/site/book').text)  # requestable, never bookable
        with patch.dict(os.environ, {'PUBLIC_PREVIEW_MODE': 'true', 'RAILWAY_ENVIRONMENT_NAME': 'other', 'RAILWAY_PROJECT_ID': '97a71288-74a7-4405-9789-b74fda7b8939'}):
            self.assertNotIn('/site/book?service=ac-check', self.client.get('/site/book').text)

    def test_website_booking_and_request_reach_the_owner_queue(self):
        from app.dispatch_model import DispatchItem
        from app.routes import dispatch
        slot_id = self.slot(weekday_at(11))
        self.assertEqual(self.client.post('/site/book', data=self.form(slot_id), follow_redirects=False).status_code, 303)
        tow = {'service_line': 'towing', 'where': 'roadside', 'location': 'I-10 mile 140', 'description': 'Made-up: will not start on the shoulder.',
               'first_name': 'Tow', 'last_name': 'Visitor', 'phone': '602-555-0144', 'contact_method': 'text', 'make': 'Ford', 'model': 'Focus'}
        self.assertEqual(self.client.post('/site/estimate', data=tow, follow_redirects=False).status_code, 303)
        with SessionLocal() as db:
            booked, request = db.query(DispatchItem).order_by(DispatchItem.id).all()
            self.assertEqual((booked.status, booked.draft_reply), ('routine', ''))
            self.assertEqual((request.status, request.urgency), ('needs_owner', 'urgent'))
            text = dispatch._alert_text(db, request)
            self.assertIn('Nothing was sent to them', text)
            self.assertIn('URGENT', text)
            self.assertNotIn('YES', text)
            self.assertIn('Nothing needed', dispatch._alert_text(db, booked))

    def test_website_items_cannot_queue_a_dashboard_reply(self):
        from app.dispatch_model import DispatchItem, DispatchOutbound
        data = {**self.form(0), 'where': 'shop', 'description': 'Synthetic intermittent brake noise.'}
        self.assertEqual(self.client.post('/site/estimate', data=data, follow_redirects=False).status_code, 303)
        self.client.post('/login', data={'username': 'fixture', 'password': 'fixture-pass'})
        with SessionLocal() as db:
            item = db.query(DispatchItem).one()
            item_id, message_id = item.id, item.last_message_id
        response = self.client.post(f'/dispatch/{item_id}/decide', data={
            'decision': 'approve', 'expected_message_id': message_id, 'reply_text': 'Synthetic draft',
        })
        self.assertEqual(response.status_code, 409)
        self.assertIn('must be contacted manually', response.text)
        self.assertEqual(self.count(DispatchOutbound), 0)

    def test_times_come_from_shop_hours_without_published_slots(self):
        start = weekday_at(11)
        auto = f'a0-{int(start.timestamp())}'
        with patch.dict(os.environ, {'PUBLIC_AUTO_TIMES': json.dumps({'resources': ['bay-1'], 'step_minutes': 30})}):
            page = self.client.get('/site/book?service=diagnostic').text
            self.assertIn(f'value="{auto}"', page)
            self.assertIn(f'value="a0-{int((start + timedelta(minutes=30)).timestamp())}"', page)
            booked = self.client.post('/site/book', data=self.form(auto), follow_redirects=False)
            self.assertEqual(booked.status_code, 303, booked.text)
            page = self.client.get('/site/book?service=diagnostic').text
            # The hour and the one-hour shop buffer are gone; later times stay open.
            self.assertNotIn(f'value="{auto}"', page)
            self.assertNotIn(f'value="a0-{int((start + timedelta(minutes=90)).timestamp())}"', page)
            self.assertIn(f'value="a0-{int((start + timedelta(hours=2)).timestamp())}"', page)
            # Forged or misaligned generated times are refused.
            for forged in (f'a0-{int(start.timestamp()) + 60}', f'a9-{int(start.timestamp())}', 'a0-nope',
                           f'a0-{int(weekday_at(7).timestamp())}'):
                self.assertEqual(self.client.post('/site/book', data=self.form(forged, phone='602-555-0188')).status_code, 409, forged)
        with SessionLocal() as db:
            appointment = db.query(Appointment).one()
            self.assertEqual(appointment.resource_id, 'bay-1')
            self.assertEqual(appointment.starts_at, start.astimezone(timezone.utc))
        # Turned off: only published slots are offered.
        self.assertNotIn('value="a0-', self.client.get('/site/book?service=diagnostic').text)

    def test_brake_package_books_at_a_starting_price_for_review(self):
        from app.dispatch_model import DispatchItem
        slot_id = self.slot(weekday_at(11), minutes=120)
        page = self.client.get('/site/book?service=brake-pads-rotors').text
        self.assertIn('From $300 per axle', page)
        self.assertIn('Pickup or large SUV · from $400', page)
        missing = self.client.post('/site/book', data=self.form(slot_id, service='brake-pads-rotors'))
        self.assertEqual(missing.status_code, 422)
        self.assertIn('Choose your type of vehicle', missing.text)
        done = self.client.post('/site/book', data=self.form(slot_id, service='brake-pads-rotors', vehicle_class='suv', axles='2'),
                                follow_redirects=False)
        self.assertEqual(done.status_code, 303, done.text)
        received = self.client.get('/site/book/received').text
        self.assertIn('From $700 for 2 axles', received)
        self.assertIn('Final price is confirmed', received)
        with SessionLocal() as db:
            appointment = db.query(Appointment).one()
            self.assertEqual(float(appointment.booked_value), 700)
            self.assertIn('Confirm VIN parts fitment', appointment.repair_order.concern if hasattr(appointment, 'repair_order') else
                          db.get(RepairOrder, appointment.repair_order_id).concern)
            item = db.query(DispatchItem).one()
            self.assertEqual(item.status, 'needs_owner')  # a starting price is never just FYI
            self.assertIn('confirm the final price', item.summary)

    def test_only_approved_services_can_be_booked(self):
        slot_id = self.slot(weekday_at(11), minutes=90)
        with patch.dict(os.environ, {'PUBLIC_BOOKING_SERVICES': 'pre-purchase,oil-service'}):
            self.assertNotIn('Basic in-shop diagnostic screening', self.client.get('/site/book').text)
            response = self.client.post('/site/book', data=self.form(slot_id))
            self.assertEqual(response.status_code, 422)
            self.assertIn('Choose a service', response.text)
            self.assertEqual(self.client.post('/site/book', data=self.form(slot_id, service='oil-service'), follow_redirects=False).status_code, 422)
            self.assertEqual(self.client.post('/site/book', data=self.form(slot_id, service='pre-purchase'), follow_redirects=False).status_code, 303)
        self.assertEqual(self.count(Appointment), 1)

    def test_missing_details_book_nothing(self):
        slot_id = self.slot(weekday_at(11))
        for changes, message in [({'phone': '123'}, '10-digit'), ({'make': ''}, 'make and model'), ({'slot_id': ''}, 'Choose a time')]:
            response = self.client.post('/site/book', data={**self.form(slot_id), **changes})
            self.assertEqual(response.status_code, 422, message)
            self.assertIn(message, response.text)
        self.assertEqual((self.count(Appointment), self.count(RepairOrder)), (0, 0))

    # ── Fleet customers booking from their customer link (app/fleet_links.py) ──
    def fleet(self, customer_type='fleet', fleet_name='Hamblin Rentals'):
        """A fleet owner with two vehicles and a job link, and someone else's vehicle. Returns ids and the token."""
        with SessionLocal() as db:
            owner = Customer(customer_type=customer_type, fleet_name=fleet_name, first_name='Dana', last_name='Fleetowner',
                             phone='(630) 555-0199', email='fleet@example.com')
            other = Customer(first_name='Pat', last_name='Stranger', phone='(602) 555-0123')
            db.add_all([owner, other]); db.flush()
            tiguan = Vehicle(customer_id=owner.id, year=2020, make='Volkswagen', model='Tiguan', vin='3VV3B7AX6LM000001', mileage=50000)
            x3 = Vehicle(customer_id=owner.id, year=2016, make='BMW', model='X3', vin='5UXWX9C50G0000002')
            theirs = Vehicle(customer_id=other.id, year=2012, make='Honda', model='Civic')
            db.add_all([tiguan, x3, theirs]); db.flush()
            job = RepairOrder(customer_id=owner.id, vehicle_id=tiguan.id, status='complete', public_token='fleet-token-' + 'f' * 30)
            db.add(job); db.commit()
            return {'owner': owner.id, 'other': other.id, 'tiguan': tiguan.id, 'x3': x3.id, 'theirs': theirs.id,
                    'token': job.public_token, 'job': job.id}

    def fleet_form(self, slot_id, f, vehicle, **changes):
        data = {'service': 'diagnostic', 'slot_id': str(slot_id), 'fleet': f['token'], 'vehicle': str(vehicle),
                'contact_method': 'text', 'mileage': '61000', 'notes': 'Made-up test: check engine light.'}
        return {**data, **changes}

    def test_fleet_link_books_on_the_fleet_customer_and_the_vehicle_picked(self):
        f = self.fleet()
        slot_id = self.slot(weekday_at(11))
        page = self.client.get(f"/site/book?service=diagnostic&fleet={f['token']}&vehicle={f['x3']}")
        self.assertEqual(page.status_code, 200)
        self.assertIn('Booking for Hamblin Rentals', page.text)
        self.assertIn('2016 BMW X3', page.text)
        self.assertNotIn('name="first_name"', page.text)  # who they are comes from their record
        self.assertIn(f'name="fleet" value="{f["token"]}"', page.text)
        before = self.count(Customer)
        response = self.client.post('/site/book', data=self.fleet_form(slot_id, f, f['x3']), follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(self.count(Customer), before)  # no new customer record
        with SessionLocal() as db:
            order = db.query(RepairOrder).filter(RepairOrder.id != f['job']).one()
            self.assertEqual((order.customer_id, order.vehicle_id), (f['owner'], f['x3']))
            self.assertIn('Booked by fleet customer Hamblin Rentals from their customer link', order.concern)
            self.assertIn('for their 2016 BMW X3', order.concern)
            self.assertEqual(order.mileage_in, 61000)
            appt = db.query(Appointment).filter(Appointment.repair_order_id == order.id).one()
            self.assertEqual(appt.status, 'confirmed')
            self.assertEqual(appt.starts_at.astimezone(timezone.utc), weekday_at(11).astimezone(timezone.utc))
            self.assertEqual(db.get(Vehicle, f['x3']).mileage, 61000)
        received = self.client.get('/site/book/received')
        self.assertIn(f'/status/{f["token"]}#fleet', received.text)

    def test_fleet_link_books_a_new_vehicle_onto_the_fleet(self):
        f = self.fleet()
        slot_id = self.slot(weekday_at(13))
        data = self.fleet_form(slot_id, f, 'new', year='2019', make='Ford', model='Transit', vin='')
        response = self.client.post('/site/book', data=data, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        with SessionLocal() as db:
            order = db.query(RepairOrder).filter(RepairOrder.id != f['job']).one()
            self.assertEqual(order.customer_id, f['owner'])
            vehicle = db.get(Vehicle, order.vehicle_id)
            self.assertEqual((vehicle.customer_id, vehicle.year, vehicle.make, vehicle.model), (f['owner'], 2019, 'Ford', 'Transit'))
            self.assertIn('for a vehicle not on file yet', order.concern)

    def test_fleet_link_cannot_book_someone_elses_vehicle_or_from_a_non_fleet_link(self):
        f = self.fleet()
        slot_id = self.slot(weekday_at(11))
        page = self.client.get(f"/site/book?service=diagnostic&fleet={f['token']}&vehicle={f['theirs']}")
        self.assertNotIn('Booking for', page.text)  # plain website booking, nothing of the fleet shown
        response = self.client.post('/site/book', data=self.fleet_form(slot_id, f, f['theirs']), follow_redirects=False)
        self.assertEqual(response.status_code, 422)
        self.assertIn('booking link has expired', response.text)
        with SessionLocal() as db:
            self.assertEqual(db.query(RepairOrder).count(), 1)
            self.assertEqual(db.query(Appointment).count(), 0)
        # A made-up token, and an individual customer's link, book nothing either.
        bad = self.client.post('/site/book', data={**self.fleet_form(slot_id, f, f['x3']), 'fleet': 'not-a-real-token'}, follow_redirects=False)
        self.assertEqual(bad.status_code, 422)
        with SessionLocal() as db:
            db.get(Customer, f['owner']).customer_type = 'individual'
            db.commit()
        page = self.client.get(f"/site/book?service=diagnostic&fleet={f['token']}&vehicle={f['x3']}")
        self.assertNotIn('Booking for', page.text)
        self.assertEqual(self.client.post('/site/book', data=self.fleet_form(slot_id, f, f['x3']), follow_redirects=False).status_code, 422)
        with SessionLocal() as db:
            self.assertEqual(db.query(Appointment).count(), 0)

    def test_fleet_booking_still_asks_how_to_reach_them(self):
        f = self.fleet()
        slot_id = self.slot(weekday_at(11))
        response = self.client.post('/site/book', data=self.fleet_form(slot_id, f, f['x3'], contact_method=''), follow_redirects=False)
        self.assertEqual(response.status_code, 422)
        self.assertIn('Choose how we should reach you', response.text)
        with SessionLocal() as db:
            self.assertEqual(db.query(Appointment).count(), 0)

    def test_simultaneous_requests_for_one_time_only_one_wins(self):
        slot_id = self.slot(weekday_at(11))

        def attempt(n):
            with TestClient(app) as client:
                return client.post('/site/book', data=self.form(slot_id, phone=f'602-555-01{n:02d}', last_name=f'Racer{n}'),
                                   follow_redirects=False).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = sorted(pool.map(attempt, [1, 2]))
        self.assertEqual(codes, [303, 409])
        self.assertEqual(self.count(Appointment), 1)


if __name__ == '__main__':
    unittest.main()
