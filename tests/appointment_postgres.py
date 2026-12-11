"""Run in a separate process against a disposable local PostgreSQL database only."""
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
os.environ['IDLE_ALERTS'] = 'off'  # each TestClient opens a new event loop; the idle-alert timer from #340 would bind to a closed one
os.environ['VEHICLE_DETAILS'] = 'off'  # same: the VIN fill timer would bind to a closed loop
os.environ['SECRET_KEY'] = 'test-only-secret'
os.environ['LIVE_OVERLAY_TOKEN'] = 'overlay-fixture-token'
os.environ['SHOP_HOURS_JSON'] = '{"0":["10:00","18:00"],"1":["10:00","18:00"],"2":["10:00","18:00"],"3":["10:00","18:00"],"4":["10:00","18:00"]}'
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from app.main import app
from app.database import Base, engine, SessionLocal
from app.models import Customer, Vehicle, RepairOrder, User
from app.appointment_model import Appointment, BookingSlot
from app.auth import hash_password
from zoneinfo import ZoneInfo

class PostgreSQLWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Recreate only the explicitly named disposable fixture database tables.
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine, tables=[t for t in Base.metadata.sorted_tables if t.name not in ('appointments', 'booking_slots', 'dispatch_items', 'dispatch_events', 'dispatch_policies', 'dispatch_audit', 'dispatch_outbound', 'dispatch_sync', 'service_leads', 'service_lead_audit')])
        migrations = [Path(p).read_text() for p in ('migrations/20261031_appointments.sql', 'migrations/20261102_live_overlay.sql', 'migrations/20261102_dispatcher.sql', 'migrations/20261102_dispatch_draft.sql', 'migrations/20261102_dispatch_contact.sql', 'migrations/20261103_dispatch_call.sql', 'migrations/20261129_shops.sql', 'migrations/20261130_shops_public.sql')]
        with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
            for migration in migrations * 2:  # additive migrations are repeatable
                conn.execute(text(migration))
            # The dispatcher migration must reverse cleanly and reapply.
            conn.execute(text(Path('migrations/20261102_dispatcher.down.sql').read_text()))
            assert 'dispatch_items' not in inspect(conn).get_table_names()
            conn.execute(text(migrations[2]))
            conn.execute(text(migrations[3]))
            conn.execute(text(migrations[4]))
            conn.execute(text(migrations[5]))
            # The shops migration adds shop_id to appointments (built above from SQL) and must reverse and reapply.
            conn.execute(text(Path('migrations/20261130_shops_public.down.sql').read_text()))
            conn.execute(text(Path('migrations/20261129_shops.down.sql').read_text()))
            assert 'shops' not in inspect(conn).get_table_names()
            conn.execute(text(migrations[6]))
            conn.execute(text(migrations[7]))
            assert 'shop_id' in {c['name'] for c in inspect(conn).get_columns('dispatch_items')}
            assert 'shop_id' in {c['name'] for c in inspect(conn).get_columns('appointments')}
        with SessionLocal() as db:
            owner = User(username='fixture', password_hash=hash_password('fixture-pass'), role='admin')
            customer = Customer(first_name='TEST', last_name='ONLY')
            db.add_all([owner, customer]); db.flush()
            vehicle = Vehicle(customer_id=customer.id, make='TEST', model='ONLY')
            db.add(vehicle); db.flush()
            ro = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, public_token='fixture-only')
            other = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, public_token='fixture-other')
            db.add_all([ro, other]); db.commit()
            cls.ro_id = ro.id
            cls.other_ro_id = other.id  # a second job, for two different jobs wanting the same bay

    def setUp(self):
        with SessionLocal() as db:
            db.query(Appointment).delete(); db.query(BookingSlot).delete(); db.commit()
        self.client = TestClient(app)
        self.client.post('/login', data={'username':'fixture', 'password':'fixture-pass'})
        start = (datetime.now(ZoneInfo('America/Phoenix')) + timedelta(days=7)).replace(hour=11,minute=0,second=0,microsecond=0)
        while start.weekday() > 4: start += timedelta(days=1)
        self.payload = dict(repair_order_id=self.ro_id, resource_id='bay-1', starts_at=start.isoformat(), ends_at=(start+timedelta(hours=1)).isoformat())

    def tearDown(self):
        self.client.close()

    def book(self, **changes):
        return self.client.post('/appointments/', json={**self.payload, **changes})

    def test_calendar_and_complete_lifecycle(self):
        self.assertEqual(self.client.get('/appointments/calendar').status_code, 200)
        created = self.book(); self.assertEqual(created.status_code, 201, created.text)
        ident = created.json()['id']
        self.assertEqual(self.client.post(f'/appointments/{ident}/complete').status_code, 409)
        self.assertEqual(self.client.post(f'/appointments/{ident}/confirm').json()['status'], 'confirmed')
        self.assertEqual(self.client.post(f'/appointments/{ident}/complete').json()['status'], 'completed')
        self.assertEqual(self.client.post(f'/appointments/{ident}/cancel').status_code, 409)
        self.assertEqual(self.client.get('/appointments/').json()[0]['status'], 'completed')
        self.assertEqual(self.book().status_code, 201)

    def test_confirm_adds_reminder_task_and_cancel_closes_it(self):
        from app.imperial_task_model import ImperialTask
        with patch.dict(os.environ, {'IMPERIAL_TASKS_ENABLED': 'true'}):
            done = self.book().json()['id']
            self.assertEqual(self.client.post(f'/appointments/{done}/confirm').status_code, 200)
            self.assertEqual(self.client.post(f'/appointments/{done}/complete').status_code, 200)
            start = datetime.fromisoformat(self.payload['starts_at']) + timedelta(hours=3)
            later = self.book(starts_at=start.isoformat(), ends_at=(start + timedelta(hours=1)).isoformat()).json()['id']
            self.assertEqual(self.client.post(f'/appointments/{later}/confirm').status_code, 200)
            with SessionLocal() as db:
                task = db.query(ImperialTask).filter_by(source='appointment', external_id=str(later)).one()
                self.assertEqual(task.status, 'open')
                self.assertEqual(task.due_at, start.astimezone(timezone.utc))
                self.assertIn(f'job #{self.ro_id}', task.title)
            self.assertEqual(self.client.post(f'/appointments/{later}/cancel').status_code, 200)
            with SessionLocal() as db:
                states = {t.external_id: t.status for t in db.query(ImperialTask).filter_by(source='appointment')
                          if t.external_id in (str(done), str(later))}
            self.assertEqual(states, {str(done): 'done_verified', str(later): 'cancelled'})

    def test_assistant_confirms_only_with_its_scope_and_it_is_logged(self):
        from app import agent_keys
        from app.agent_keys import AgentAction
        from app.imperial_task_model import ImperialTask
        with patch.dict(os.environ, {'IMPERIAL_TASKS_ENABLED': 'true', 'AGENT_API_ENABLED': 'true'}):
            with SessionLocal() as db:
                owner_id = db.query(User).filter_by(username='fixture').one().id
                for old in agent_keys.active_keys(db):
                    agent_keys.revoke(db, old.id, owner_id)
                _, raw = agent_keys.issue(db, owner_id, 'Claude', list(agent_keys.SCOPES))
            headers = {'Authorization': f'Bearer {raw}'}
            booked = self.client.post('/internal/agent/v1/appointments', headers=headers, json=self.payload)
            self.assertEqual(booked.status_code, 201, booked.text)
            ident = booked.json()['id']
            got = self.client.post(f'/internal/agent/v1/appointments/{ident}/confirm', headers=headers)
            self.assertEqual(got.json(), {'id': ident, 'status': 'confirmed'})
            self.assertEqual(self.client.post(f'/internal/agent/v1/appointments/{ident}/confirm',
                                              headers=headers).status_code, 409)
            with SessionLocal() as db:
                self.assertEqual(db.query(ImperialTask).filter_by(source='appointment', external_id=str(ident)).count(), 1)
                self.assertTrue(db.query(AgentAction).filter_by(action='appointment.confirm', target_id=ident).count())

    def test_cancellation_releases_resource(self):
        ident = self.book().json()['id']
        self.assertEqual(self.client.post(f'/appointments/{ident}/cancel').json()['status'], 'cancelled')
        self.assertEqual(self.client.post(f'/appointments/{ident}/confirm').status_code, 409)
        self.assertEqual(self.book().status_code, 201)

    def test_conflict_normalization_back_to_back_and_other_bay(self):
        self.assertEqual(self.book().status_code, 201)
        # Another job can't take the same bay at the same time, however the bay is typed.
        self.assertEqual(self.book(repair_order_id=self.other_ro_id, resource_id=' BAY-1 ').status_code, 409)
        self.assertEqual(self.book(repair_order_id=self.other_ro_id, resource_id='bay-2').status_code, 201)
        end = datetime.fromisoformat(self.payload['ends_at'])
        self.assertEqual(self.book(starts_at=end.isoformat(), ends_at=(end+timedelta(hours=1)).isoformat()).status_code, 409)
        after_buffer = end + timedelta(hours=1)
        self.assertEqual(self.book(starts_at=after_buffer.isoformat(), ends_at=(after_buffer+timedelta(hours=1)).isoformat()).status_code, 201)

    def test_mobile_travel_blocks_time_before_the_visit(self):
        start = datetime.fromisoformat(self.payload['starts_at'])
        self.assertEqual(self.book().status_code, 201)  # shop job, blocked one hour after it ends
        visit = start + timedelta(hours=2, minutes=30)
        mobile = dict(location='mobile', starts_at=visit.isoformat(), ends_at=(visit+timedelta(hours=1)).isoformat())
        self.assertEqual(self.book(travel_minutes=45, **mobile).status_code, 409)
        self.assertEqual(self.book(travel_minutes=30, **mobile).status_code, 201)
        self.assertEqual(self.book(location='mobile').status_code, 422)

    def test_dispatch_intake_is_idempotent_on_postgresql(self):
        message = dict(conversationId='CNfixture', messageId='ACfixture-1', phone='+16025550100', body='Fuel leak and shaking on my 2013 Ford')
        from app.routes import internal_messaging
        with patch.object(internal_messaging, 'INTERNAL_API_KEY', 'fixture-key'):
            headers = {'X-Internal-Key': 'fixture-key'}
            first = self.client.post('/internal/dispatch/intake', json=message, headers=headers)
            again = self.client.post('/internal/dispatch/intake', json=message, headers=headers)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertTrue(first.json()['recorded'])
        self.assertTrue(again.json()['duplicate'])

    def test_simultaneous_bookings_only_one_wins(self):
        # Two different jobs reach for the same bay and time at once: one gets it, the other a 409.
        def attempt(ro_id):
            with TestClient(app) as client:
                client.post('/login', data={'username':'fixture','password':'fixture-pass'})
                return client.post('/appointments/', json={**self.payload, 'repair_order_id': ro_id}).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(attempt, [self.ro_id, self.other_ro_id])), [201,409])
        with SessionLocal() as db:
            self.assertEqual(db.query(Appointment).count(), 1)

    def test_same_visit_sent_twice_at_once_books_one_visit(self):
        # A double tap: the same job, bay and time sent twice at once makes one visit, and both get its id.
        def attempt(_):
            with TestClient(app) as client:
                client.post('/login', data={'username':'fixture','password':'fixture-pass'})
                got = client.post('/appointments/', json=self.payload)
                return got.status_code, got.json()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, range(2)))
        self.assertEqual([code for code, _ in results], [201, 201])
        self.assertEqual(len({body['id'] for _, body in results}), 1)
        self.assertEqual(sorted(bool(body.get('already_booked')) for _, body in results), [False, True])
        with SessionLocal() as db:
            self.assertEqual(db.query(Appointment).count(), 1)

    def test_one_job_one_visit_at_a_time(self):
        first = self.book()
        self.assertEqual(first.status_code, 201)
        again = self.book(resource_id=' BAY-1 ')  # the same visit sent again, bay typed differently
        self.assertEqual(again.status_code, 201)
        self.assertEqual(again.json(), {**first.json(), 'already_booked': True})
        # The same job in another bay over the same time is a second, overlapping visit: refused.
        self.assertEqual(self.book(resource_id='bay-2').status_code, 409)
        with SessionLocal() as db:
            self.assertEqual(db.query(Appointment).count(), 1)

    def test_authentication_and_validation(self):
        with TestClient(app) as client:
            self.assertEqual(client.get('/appointments/').status_code,401)
            self.assertEqual(client.post('/appointments/',json=self.payload).status_code,401)
        self.assertEqual(self.book(resource_id='   ').status_code,422)
        self.assertEqual(self.book(repair_order_id=999999).status_code,404)
        self.assertEqual(self.client.post('/appointments/999999/confirm').status_code,404)
        self.assertEqual(self.book(starts_at='2000-01-03T11:00:00-07:00', ends_at='2000-01-03T12:00:00-07:00').status_code,422)
        self.assertEqual(self.book(starts_at=self.payload['starts_at'][:19], ends_at=self.payload['ends_at'][:19]).status_code,422)

    def overlay(self):
        with TestClient(app) as anonymous:
            response = anonymous.get('/live/overlay/overlay-fixture-token/data')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_overlay_counts_booked_value_and_frees_slots(self):
        slot = self.client.post('/live/slots', json={k: self.payload[k] for k in ('resource_id', 'starts_at', 'ends_at')})
        self.assertEqual(slot.status_code, 201, slot.text)
        data = self.overlay()
        self.assertEqual((data['booked_count'], data['booked_value'], data['goal'], data['open_count']), (0, 0, 500, 1))
        self.assertEqual(self.client.post('/live/slots', json={k: self.payload[k] for k in ('resource_id', 'starts_at', 'ends_at')}).status_code, 409)

        ident = self.book(booked_value='325.50').json()['id']
        data = self.overlay()
        self.assertEqual((data['booked_count'], data['booked_value'], data['open_count'], data['open_times']), (1, 325.5, 0, []))
        self.assertNotIn('TEST', str(data))  # no customer or vehicle details reach the stream

        self.client.post(f'/appointments/{ident}/cancel')
        data = self.overlay()
        self.assertEqual((data['booked_count'], data['booked_value'], data['open_count']), (0, 0, 1))

        self.assertEqual(self.client.post(f"/live/slots/{slot.json()['id']}/remove").status_code, 200)
        self.assertEqual(self.overlay()['open_count'], 0)

    def test_slot_rules_and_control_data(self):
        body = {k: self.payload[k] for k in ('resource_id', 'starts_at', 'ends_at')}
        self.assertEqual(self.client.post('/live/slots', json={**body, 'starts_at': '2000-01-03T11:00:00-07:00', 'ends_at': '2000-01-03T12:00:00-07:00'}).status_code, 422)
        with TestClient(app) as anonymous:
            self.assertEqual(anonymous.post('/live/slots', json=body).status_code, 401)
            self.assertEqual(anonymous.get('/live/control/data').status_code, 401)
        self.assertEqual(self.book(booked_value='-1').status_code, 422)
        self.client.post('/live/slots', json=body)
        self.book(booked_value='100')
        control = self.client.get('/live/control/data').json()
        self.assertEqual(control['booked_today'][0]['customer'], 'TEST ONLY')
        self.assertEqual(self.client.get('/live/control').status_code, 200)

if __name__ == '__main__': unittest.main()
