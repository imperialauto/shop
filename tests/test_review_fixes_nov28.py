"""Fixes from the Nov 28 code review: closed-job lines, new-job vehicle check, work clocks stopping, one visit at a
time per job, referral credit on deposit-paid invoices, Home and Money agreeing on the week, who records payments,
store credit used once, Quo time limits and one send per tap. Made-up data in a private SQLite database only;
nothing is texted or called."""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import fixture_environment  # noqa: F401
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session as OrmSession

from test_agent_api import PASSWORD, _Setup
from test_appointments_calendar_tab import _Calendar, phoenix_tomorrow_at

from app import calendar_feed, home_summary, job_deposits, referrals, shop_board
from app.appointment_model import Appointment
from app.appointments import PHOENIX
from app.auth import hash_password
from app.dispatch_model import DispatchItem, DispatchOutbound
from app.models import Customer, Invoice, JobDeposit, LineItem, Payment, RepairOrder, User, Vehicle
from app.referral_model import CustomerCredit, Referral
from app.routes import finance, webhooks
from app.routes.dispatch import queued_replies


class _Shop(_Setup):
    """Owner (1), office (2) and tech (3) logins, and one customer with a car."""

    def setUp(self):
        super().setUp()
        with self.Session() as db:
            db.add(User(id=3, username="tech", password_hash=hash_password(PASSWORD), role="tech"))
            customer = Customer(first_name="Testa", last_name="Example", phone="+16025550199")
            db.add(customer)
            db.flush()
            car = Vehicle(customer_id=customer.id, year=2015, make="Testmake", model="Fixture")
            db.add(car)
            db.commit()
            self.customer_id, self.car_id = customer.id, car.id

    def job(self, status="in_progress", amount=100.0, approval="approved", customer_id=None, car_id=None):
        with self.Session() as db:
            ro = RepairOrder(customer_id=customer_id or self.customer_id, vehicle_id=car_id or self.car_id,
                             status=status, public_token=os.urandom(8).hex())
            db.add(ro)
            db.flush()
            db.add(LineItem(repair_order_id=ro.id, description="Replace brake pads", item_type="labor", quantity=1,
                            unit_price=amount, approval=approval))
            db.commit()
            return ro.id

    def lines(self, ro_id):
        with self.Session() as db:
            rows = db.query(LineItem).filter_by(repair_order_id=ro_id).all()
            return len(rows), round(sum(li.total for li in rows), 2)


# a. Estimate lines on a closed job ------------------------------------------------------------------------
class ClosedJobLineTests(_Shop):
    LINE = {"description": "Late add: wiper blades", "item_type": "part", "quantity": "1", "unit_price": "40"}

    def test_no_line_is_added_to_a_finished_or_closed_job(self):
        owner = self.sign_in()
        for status in ("complete", "delivered", "cancelled"):
            ro_id = self.job(status=status)
            before = self.lines(ro_id)
            added = owner.post(f"/ro/{ro_id}/add-line-item", data=self.LINE)
            self.assertEqual(added.status_code, 303, status)
            self.assertIn("line_error=closed", added.headers["location"])
            package = owner.post(f"/ro/{ro_id}/add-package", data={"package": "anything"})
            self.assertIn("line_error=closed", package.headers["location"])
            self.assertEqual(self.lines(ro_id), before, status)  # job total unchanged
            page = owner.get(f"/ro/{ro_id}")
            self.assertEqual(page.status_code, 200)
            self.assertNotIn(f'action="/ro/{ro_id}/add-line-item"', page.text)
            self.assertIn("finished or closed", page.text)

    def test_lines_on_a_closed_job_cant_be_edited_or_deleted(self):
        ro_id = self.job(status="complete", approval=None)
        with self.Session() as db:
            li = db.query(LineItem).filter_by(repair_order_id=ro_id).one()
            line_id = li.id
        owner = self.sign_in()
        edit = owner.post(f"/ro/{ro_id}/edit-line-item/{line_id}",
                          data={"description": "Changed", "item_type": "labor", "quantity": "3", "unit_price": "100",
                                "revision": "x"})
        self.assertEqual(edit.status_code, 409)
        self.assertIn("finished or closed", edit.text)
        self.assertEqual(owner.post(f"/ro/{ro_id}/delete-line-item/{line_id}").status_code, 409)
        self.assertEqual(self.lines(ro_id), (1, 100.0))

    def test_open_job_still_takes_lines_and_the_assistant_is_refused_too(self):
        ro_id = self.job(status="in_progress")
        self.assertEqual(self.sign_in().post(f"/ro/{ro_id}/add-line-item", data=self.LINE).status_code, 302)
        self.assertEqual(self.lines(ro_id), (2, 140.0))
        closed = self.job(status="delivered")
        _, headers = self.issue()
        refused = self.client.post(f"/internal/agent/v1/jobs/{closed}/lines", headers=headers,
                                   json=[{"description": "Late add", "item_type": "labor", "quantity": 1, "unit_price": 50}])
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(self.lines(closed), (1, 100.0))


# b. New job: the vehicle must be the customer's ---------------------------------------------------------
class NewJobVehicleTests(_Shop):
    def test_someone_elses_vehicle_is_refused(self):
        with self.Session() as db:
            other = Customer(first_name="Other", last_name="Person", phone="+16025550188")
            db.add(other)
            db.flush()
            their_car = Vehicle(customer_id=other.id, year=2010, make="Othermake", model="Car")
            db.add(their_car)
            db.commit()
            their_car_id = their_car.id
        owner = self.sign_in()
        refused = owner.post("/ro/new", data={"customer_id": self.customer_id, "vehicle_id": their_car_id})
        self.assertEqual(refused.status_code, 422)
        self.assertIn("belongs to another customer", refused.text)
        with self.Session() as db:
            self.assertEqual(db.query(RepairOrder).count(), 0)
        made = owner.post("/ro/new", data={"customer_id": self.customer_id, "vehicle_id": self.car_id})
        self.assertEqual(made.status_code, 302)
        with self.Session() as db:
            ro = db.query(RepairOrder).one()
            self.assertEqual((ro.customer_id, ro.vehicle_id), (self.customer_id, self.car_id))


# c. Work clocks stop when the job is finished or closed -------------------------------------------------
class WorkClockTests(_Shop):
    def start_clock(self, ro_id, hours_ago=2):
        with self.Session() as db:
            started = shop_board.now_local() - timedelta(hours=hours_ago)
            self.assertTrue(shop_board.set_clock(db, db.get(User, 3), ro_id, True, now=started))

    def clock(self, ro_id):
        with self.Session() as db:
            return shop_board.job_clocks(db)[ro_id]

    def test_marking_complete_stops_the_clock_with_the_time_worked(self):
        ro_id = self.job(status="in_progress")
        self.start_clock(ro_id)
        self.assertIsNotNone(self.clock(ro_id)["on"])
        moved = self.sign_in().post(f"/ro/{ro_id}/update-status", data={"status": "complete"})
        self.assertEqual(moved.status_code, 302)
        clock = self.clock(ro_id)
        self.assertIsNone(clock["on"])
        self.assertIsNone(clock["by"]["u3"]["on"])
        self.assertGreaterEqual(clock["spent"], 2 * 3600 - 60)
        self.assertLess(clock["spent"], 2 * 3600 + 120)
        self.assertEqual(sum(clock["days"].values()), clock["spent"])  # the end time is recorded per day
        later = shop_board.worked_seconds(clock, shop_board.now_local() + timedelta(hours=5))
        self.assertEqual(later, clock["spent"])  # it no longer runs

    def test_assistant_finishing_a_job_stops_it_too_and_other_jobs_keep_running(self):
        ro_id, other = self.job(status="in_progress"), self.job(status="in_progress")
        self.start_clock(ro_id)
        self.start_clock(other, hours_ago=1)
        _, headers = self.issue()
        done = self.client.post(f"/internal/agent/v1/jobs/{ro_id}/status", headers=headers, json={"status": "complete"})
        self.assertEqual(done.status_code, 200, done.text)
        self.assertIsNone(self.clock(ro_id)["on"])
        self.assertIsNotNone(self.clock(other)["on"])


# d. One visit at a time per job --------------------------------------------------------------------------
class OneVisitAtATimeTests(_Calendar):
    def book(self, client, start, hours=1, resource="bay 1"):
        return client.post("/appointments/", json={
            "repair_order_id": self.ids.job, "resource_id": resource, "starts_at": start.isoformat(),
            "ends_at": (start + timedelta(hours=hours)).isoformat(), "location": "shop", "travel_minutes": 0})

    def visits(self):
        with self.Session() as db:
            return db.query(Appointment).filter_by(repair_order_id=self.ids.job).count()

    def test_overlapping_visit_is_refused_same_booking_twice_is_one_visit(self):
        client = self.sign_in()
        with self.postgres_shim():
            first = self.book(client, phoenix_tomorrow_at(10))
            self.assertEqual(first.status_code, 201, first.text)
            again = self.book(client, phoenix_tomorrow_at(10))  # a double tap or a retry
            self.assertEqual(again.json()["id"], first.json()["id"])
            self.assertTrue(again.json()["already_booked"])
            self.assertEqual(self.visits(), 1)
            overlap = self.book(client, phoenix_tomorrow_at(10).replace(minute=30), resource="bay 2")
            self.assertEqual(overlap.status_code, 409)
            self.assertIn("already has a visit", overlap.text)
            self.assertEqual(self.visits(), 1)
            later = self.book(client, phoenix_tomorrow_at(14))  # a second day's work is still a new visit
            self.assertEqual(later.status_code, 201, later.text)
            self.assertEqual(self.visits(), 2)


# e. Referral credit when deposits pay the invoice -------------------------------------------------------
class DepositReferralTests(_Shop):
    def test_invoice_paid_by_deposit_earns_the_referrer_credit(self):
        with patch.dict(os.environ, {"REFERRALS_ENABLED": "true"}), self.Session() as db:
            referrer = Customer(first_name="Pat", last_name="Referrer", phone="+16025550177")
            db.add(referrer)
            db.flush()
            code = referrals.code_for(db, referrer, "test")
            friend = db.get(Customer, self.customer_id)
            referral, problem = referrals.record(db, friend, code, "test")
            self.assertIsNone(problem)
            db.commit()
            referrer_id, referral_id = referrer.id, referral.id
        ro_id = self.job(status="complete", amount=300.0)
        with patch.dict(os.environ, {"REFERRALS_ENABLED": "true"}):
            with self.Session() as db:
                dep, error = job_deposits.record(db, db.get(RepairOrder, ro_id), 275.0, "cash")
                self.assertIsNone(error)
            made = self.sign_in().post(f"/invoices/create/{ro_id}")
            self.assertEqual(made.status_code, 302)
        with self.Session() as db:
            invoice = db.query(Invoice).filter_by(repair_order_id=ro_id).one()
            self.assertEqual((invoice.total, invoice.paid_total, invoice.status), (275.0, 275.0, "paid"))
            credit = db.query(CustomerCredit).filter_by(customer_id=referrer_id, kind="referral").all()
            self.assertEqual([c.amount for c in credit], [25.0])
            self.assertEqual(db.get(Referral, referral_id).status, "earned")
            self.assertEqual(referrals.credit_balance(db, referrer_id), 25.0)


# f. Home and Money agree on this week's money in --------------------------------------------------------
class WeekFigureTests(_Shop):
    def test_home_counts_the_deposit_the_money_page_counts(self):
        paid_job, deposit_job = self.job(status="delivered", amount=100.0), self.job(status="in_progress", amount=400.0)
        with self.Session() as db:
            invoice = Invoice(repair_order_id=paid_job, subtotal=100, total=100, status="paid")
            db.add(invoice)
            db.flush()
            db.add(Payment(invoice_id=invoice.id, amount=100, method="cash"))
            db.add(Payment(invoice_id=invoice.id, amount=999, method="cash",
                           paid_at=datetime.utcnow() - timedelta(days=40)))  # last month: neither counts it
            db.add(JobDeposit(repair_order_id=deposit_job, amount=50, method="zelle"))
            db.commit()
        now = datetime.now(PHOENIX)
        week_start = now.date() - timedelta(days=now.weekday())
        with self.Session() as db, patch.object(calendar_feed, "upcoming", return_value=[]):
            home = home_summary.summary(db, SimpleNamespace(role="owner"), now)["money"]["paid_week"]
            money_page = finance.sales_in(db, week_start, now.date() + timedelta(days=1))
        self.assertEqual(home, 150.0)
        self.assertEqual(home, money_page)


# g. Only the owner and the office record payments -------------------------------------------------------
class PaymentRoleTests(_Shop):
    def test_tech_cant_record_a_payment_owner_and_office_can(self):
        ro_id = self.job(status="complete", amount=200.0)
        with self.Session() as db:
            invoice = Invoice(repair_order_id=ro_id, subtotal=200, total=200, status="sent")
            db.add(invoice)
            db.commit()
            invoice_id = invoice.id
        tech = self.sign_in("tech").post(f"/invoices/{invoice_id}/add-payment", data={"amount": "50", "method": "cash"})
        self.assertEqual(tech.status_code, 403)
        deposit = self.sign_in("tech").post(f"/ro/{ro_id}/deposits", data={"amount": "50", "method": "cash"})
        self.assertEqual(deposit.status_code, 403)
        with self.Session() as db:
            self.assertEqual(db.query(Payment).count(), 0)
            self.assertEqual(db.query(JobDeposit).count(), 0)
        self.assertEqual(self.sign_in("office").post(f"/invoices/{invoice_id}/add-payment",
                                                     data={"amount": "50", "method": "cash"}).status_code, 302)
        self.assertEqual(self.sign_in().post(f"/invoices/{invoice_id}/add-payment",
                                             data={"amount": "75", "method": "zelle"}).status_code, 302)
        with self.Session() as db:
            invoice = db.get(Invoice, invoice_id)
            self.assertEqual(sorted(p.amount for p in invoice.payments), [50.0, 75.0])
            self.assertEqual(invoice.balance, 75.0)
            self.assertEqual(invoice.status, "sent")


# h. A $25 store credit is used once ---------------------------------------------------------------------
class StoreCreditTests(_Shop):
    def test_credit_is_used_once_across_taps_and_jobs_with_the_customer_locked(self):
        with self.Session() as db:
            db.add(CustomerCredit(customer_id=self.customer_id, amount=25.0, kind="adjust", actor="test"))
            db.commit()
        first, second = self.job(status="complete"), self.job(status="complete")
        locked = []

        def watch(state):
            statement = state.statement
            if getattr(statement, "_for_update_arg", None) is not None:
                locked.append(str(statement.compile(dialect=postgresql.dialect())))

        event.listen(OrmSession, "do_orm_execute", watch)
        try:
            with patch.dict(os.environ, {"REFERRALS_ENABLED": "true"}):
                owner = self.sign_in()
                for ro_id in (first, first, second):  # two quick taps on one job, then the next job
                    self.assertIn(owner.post(f"/invoices/create/{ro_id}").status_code, (302, 303))
        finally:
            event.remove(OrmSession, "do_orm_execute", watch)
        with self.Session() as db:
            used = db.query(CustomerCredit).filter_by(customer_id=self.customer_id, kind="applied").all()
            self.assertEqual([(c.amount, c.repair_order_id) for c in used], [(-25.0, first)])
            self.assertEqual(referrals.credit_balance(db, self.customer_id), 0.0)
            totals = {inv.repair_order_id: inv.total for inv in db.query(Invoice)}
            self.assertEqual(totals, {first: 75.0, second: 100.0})
            self.assertEqual(db.query(LineItem).filter_by(description=referrals.CREDIT_LINE).count(), 1)
        self.assertTrue(any("FROM customers" in sql and "FOR UPDATE" in sql for sql in locked), locked)


# i. Quo calls have a time limit -------------------------------------------------------------------------
class QuoTimeoutTests(_Shop):
    def test_every_quo_call_from_python_has_a_time_limit(self):
        made = []

        class Response:
            status_code = 200
            text = "{}"

            def json(self):
                return {"data": [{"id": "PN-test"}]}

        class Client:
            def __init__(self, **kwargs):
                made.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, *args, **kwargs):
                return Response()

            async def post(self, *args, **kwargs):
                return Response()

        with patch.object(webhooks, "OPENPHONE_API_KEY", "test-only"), \
                patch.object(webhooks, "OPENPHONE_PHONE_NUMBER_ID", ""), \
                patch.object(webhooks, "_phone_number_id_cache", None), \
                patch.object(webhooks, "sending_allowed", return_value=True), \
                patch.object(webhooks.httpx, "AsyncClient", Client):
            asyncio.run(webhooks.send_sms("6025550199", "Test only"))
        self.assertEqual(len(made), 2)  # the number lookup and the send
        self.assertTrue(all(0 < kwargs.get("timeout", 0) <= 15 for kwargs in made), made)


# j. One send per tap on a customer text -----------------------------------------------------------------
class OneSendPerTapTests(_Shop):
    def test_two_quick_taps_on_send_queue_one_text(self):
        office = self.sign_in("office")
        form = {"phone": "+16025550199", "reply_text": "Your car is ready after 3.", "newest_message_id": "AC1",
                "next": f"/customers/{self.customer_id}#file"}
        for _ in range(2):
            self.assertEqual(office.post("/dispatch/compose", data=form).status_code, 303)
        with self.Session() as db:
            self.assertEqual(db.query(DispatchOutbound).count(), 1)
            self.assertEqual(db.query(DispatchItem).count(), 1)
            self.assertEqual(len(queued_replies(db)), 1)
