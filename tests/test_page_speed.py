"""Page speed: how many SQL statements Home and the TV board run, and that the TV board's refresh writes nothing.

A dozen made-up jobs, each with lines, so a per-job query shows up as a dozen extra statements."""
import os
import re
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import business_settings, calendar_feed, shop_board
from app.appointment_model import Appointment
from app.auth import hash_password
from app.database import Base, get_db
from app.dispatch_model import DispatchItem
from app.imperial_task_model import BOARD_CATEGORY, ImperialTask
from app.main import app
from app.models import Communication, Customer, LineItem, PartsOrder, RepairOrder, User, Vehicle

PASSWORD = "fixture-password-1"
JOBS = 12
STAGES = ("intake", "diagnosing", "in_progress", "waiting_approval", "waiting_parts", "approval_received", "complete")
# Ceilings with headroom over the measured counts (Nov 30, 2026, these fixtures: Home 170 -> 102 statements,
# TV refresh 177 -> 46). They don't grow with the number of open jobs any more, so a new per-job query trips them.
HOME_MAX_STATEMENTS = 120
PANEL_MAX_STATEMENTS = 55


def fixture_jobs(Session, jobs=JOBS):
    now = datetime.now(timezone.utc)
    with Session() as db:
        db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
        db.add(User(id=2, username="mike", password_hash=hash_password(PASSWORD), role="tech", full_name="Mike Fixture"))
        for n in range(1, jobs + 1):
            db.add(Customer(id=n, first_name=f"Pat{n}", last_name="Sample", phone=f"+1602555{n:04d}"))
        db.flush()
        for n in range(1, jobs + 1):
            db.add(Vehicle(id=n, customer_id=n, year=2010 + n % 10, make="Ford", model=f"Model {n}"))
        db.flush()
        for n in range(1, jobs + 1):
            db.add(RepairOrder(id=n, customer_id=n, vehicle_id=n, status=STAGES[n % len(STAGES)], public_token=f"tok{n}",
                               assigned_tech_id=2 if n % 2 else None, concern=f"Concern {n}",
                               created_at=(now - timedelta(days=n)).replace(tzinfo=None)))
        db.add(RepairOrder(id=jobs + 1, customer_id=1, vehicle_id=1, status="intake", public_token="dup"))  # same car twice
        db.add(RepairOrder(id=jobs + 2, customer_id=2, vehicle_id=2, status="delivered", public_token="gone"))
        db.flush()
        for n in range(1, jobs + 1):
            db.add(LineItem(repair_order_id=n, description="Labor", item_type="labor", quantity=1.5, unit_price=150,
                            approval="approved" if n % 3 else "pending"))
            db.add(LineItem(repair_order_id=n, description="Part", item_type="part", quantity=1, unit_price=80,
                            approval="pending" if n % 4 == 0 else None))
            db.add(Communication(repair_order_id=n, customer_id=n, direction="outbound",
                                 body=f"Approve here /a/tok{n}", created_at=(now - timedelta(hours=n)).replace(tzinfo=None)))
        db.add(PartsOrder(repair_order_id=3, vendor="AutoZone", description="Thermostat", status="ordered"))
        db.add(Appointment(repair_order_id=5, resource_id="bay-1", status="confirmed",
                           starts_at=now + timedelta(hours=2), ends_at=now + timedelta(hours=3)))
        db.add(DispatchItem(quo_conversation_id="CN1", customer_phone="+16025550001", customer_id=1, status="needs_owner",
                            category="general", summary="Customer text", last_message_id="m1"))
        db.add(ImperialTask(title="Sweep the bay", source=shop_board.SOURCE_MANUAL, external_id="manual-1",
                            category=BOARD_CATEGORY, status="open"))
        db.commit()


class Counter:
    def __init__(self, engine):
        self.engine, self.statements = engine, []

    def _record(self, conn, cursor, statement, parameters, context, executemany):
        self.statements.append(statement)

    @contextmanager
    def counting(self):
        self.statements = []
        event.listen(self.engine, "before_cursor_execute", self._record)
        try:
            yield self
        finally:
            event.remove(self.engine, "before_cursor_execute", self._record)

    @property
    def writes(self):
        # The sign-in "last used" stamp (staff_access, at most once an hour per login) is allowed: it keeps a
        # login that only runs the TV from being switched off as unused.
        return [s for s in self.statements if re.match(r"\s*(INSERT|UPDATE|DELETE)\b", s, re.I)
                and not re.match(r"\s*(INSERT INTO|UPDATE)\s+staff_access\b", s, re.I)]


class PageSpeedTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        business_settings.clear_cache()
        fixture_jobs(self.Session)

        def override():
            with self.Session() as db:
                yield db
        app.dependency_overrides[get_db] = override
        self.read_only, app.state.read_only = app.state.read_only, False
        self.env = patch.dict(os.environ, {"IMPERIAL_TASKS_ENABLED": "true", "SHOP_BOARD_ALERTS": "true"})
        self.env.start()
        self.calendar = patch.object(calendar_feed, "upcoming", return_value=[])
        self.calendar.start()
        self.counter = Counter(self.engine)
        self.client = TestClient(app)
        self.assertEqual(self.client.post("/login", data={"username": "owner", "password": PASSWORD},
                                          follow_redirects=False).status_code, 302)

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        app.state.read_only = self.read_only
        self.env.stop()
        self.calendar.stop()
        business_settings.clear_cache()
        self.engine.dispose()

    def get(self, path):
        with self.counter.counting():
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        return response

    def test_home_statement_count(self):
        self.get("/dashboard")  # warm caches (settings, templates)
        html = self.get("/dashboard").text
        count = len(self.counter.statements)
        print(f"\n[page speed] /dashboard: {count} SQL statements with {JOBS} open jobs")
        self.assertLessEqual(count, HOME_MAX_STATEMENTS)
        for n in (2, 3, 5):
            self.assertIn(f"/ro/{n}", html)

    def test_tv_refresh_statement_count(self):
        self.get("/board/panel")
        self.get("/board/panel")
        count = len(self.counter.statements)
        print(f"\n[page speed] /board/panel: {count} SQL statements with {JOBS} open jobs")
        self.assertLessEqual(count, PANEL_MAX_STATEMENTS)

    def test_tv_refresh_writes_nothing(self):
        # The fixture's customer text needs the owner but has no board to-do yet (as if its hook was missed).
        for path in ("/board/panel", "/board", "/board/manage", "/dashboard"):
            with self.subTest(path=path):
                self.get(path)
                self.assertEqual(self.counter.writes, [], path)


class BoardCatchUpTests(unittest.TestCase):
    """The alert catch-up that used to run inside the TV's refresh now runs on its own timer."""

    def setUp(self):
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from app import scheduler as jobs
        self.jobs = jobs
        self.swap = patch.object(jobs, "scheduler", AsyncIOScheduler(timezone="America/Phoenix"))
        self.swap.start()
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        fixture_jobs(self.Session)  # its customer text needs the owner and has no board to-do yet

    def tearDown(self):
        self.swap.stop()
        self.engine.dispose()

    def test_scheduled_only_while_board_alerts_are_on(self):
        with patch.dict(os.environ, {"IMPERIAL_TASKS_ENABLED": "true", "SHOP_BOARD_ALERTS": ""}):
            self.assertFalse(self.jobs.start_board_catch_up())
        self.assertEqual(self.jobs.scheduler.get_jobs(), [])
        with patch.dict(os.environ, {"IMPERIAL_TASKS_ENABLED": "true", "SHOP_BOARD_ALERTS": "true"}), \
                patch.object(self.jobs.scheduler, "start"):
            self.assertTrue(self.jobs.start_board_catch_up())
        job = self.jobs.scheduler.get_job("board_alert_catch_up_job")
        self.assertEqual(job.trigger.interval.total_seconds(), shop_board.RECONCILE_EVERY)
        self.assertEqual(job.max_instances, 1)

    def test_catch_up_adds_the_missed_alert_in_its_own_session(self):
        def alert_todos():
            with self.Session() as db:
                return db.query(ImperialTask).filter_by(source=shop_board.SOURCE_ALERT).count()
        with patch.dict(os.environ, {"IMPERIAL_TASKS_ENABLED": "true", "SHOP_BOARD_ALERTS": ""}):
            shop_board.reconcile_in_background(self.engine)
        self.assertEqual(alert_todos(), 0)  # switched off: nothing
        with patch.dict(os.environ, {"IMPERIAL_TASKS_ENABLED": "true", "SHOP_BOARD_ALERTS": "true"}):
            shop_board.reconcile_in_background(self.engine)
            shop_board.reconcile_in_background(self.engine)
        self.assertEqual(alert_todos(), 1)


if __name__ == "__main__":
    unittest.main()
