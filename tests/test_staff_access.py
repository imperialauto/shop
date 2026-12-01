"""Automatic access removal: switching a login off ends every session and clears two-step,
unused staff logins turn themselves off, and every change is logged."""
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import staff_access
from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import User
from app.passkeys import UserPasskey
from app.security import UserMfa, limiter
from app.staff_access import StaffAccess, StaffAccessLog

PASSWORD = "made-up-password-only"
ENV = {"REQUIRE_TWO_STEP": "false", "PASSKEY_FOR_MONEY": "false", "STAFF_IDLE_DAYS": "30"}


class StaffAccessTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        with self.Session() as db:
            db.add(User(id=1, username="sample-owner", password_hash=hash_password(PASSWORD), role="owner"))
            db.add(User(id=2, username="sample-tech", password_hash=hash_password(PASSWORD), role="tech"))
            db.commit()

        def override():
            with self.Session() as db:
                yield db
        app.dependency_overrides[get_db] = override
        self.addCleanup(app.dependency_overrides.pop, get_db, None)
        self.addCleanup(self.engine.dispose)
        limiter.failures.clear()
        staff_access._last_sweep[0] = 0.0
        self.owner = TestClient(app, follow_redirects=False)
        self.tech = TestClient(app, follow_redirects=False)

    def login(self, client, username):
        return client.post("/login", data={"username": username, "password": PASSWORD})

    def give_tech_two_step(self):
        with self.Session() as db:
            db.add(UserMfa(user_id=2, secret_encrypted="made-up", recovery_hashes="[]"))
            db.add(UserPasskey(user_id=2, credential_id="made-up-credential", public_key="made-up", name="Phone"))
            db.commit()

    def actions(self, user_id=2):
        with self.Session() as db:
            return [row.action for row in db.query(StaffAccessLog).filter(StaffAccessLog.user_id == user_id)
                    .order_by(StaffAccessLog.id)]

    def set_last_seen(self, user_id, days_ago):
        with self.Session() as db:
            row = db.get(StaffAccess, user_id) or StaffAccess(user_id=user_id)
            row.last_seen_at = staff_access.utc_now() - timedelta(days=days_ago)
            db.merge(row)
            db.commit()

    def test_turning_off_signs_them_out_everywhere_and_clears_two_step(self):
        self.assertEqual(self.login(self.tech, "sample-tech").headers["location"], "/my-day")
        self.assertEqual(self.tech.get("/my-day").status_code, 200)
        self.give_tech_two_step()
        self.login(self.owner, "sample-owner")
        done = self.owner.post("/settings/users/2/delete")
        self.assertEqual(done.headers["location"], "/settings?user_saved=off")

        self.assertEqual(self.tech.get("/my-day").headers["location"], "/login")
        with self.Session() as db:
            self.assertFalse(db.get(User, 2).is_active)
            self.assertIsNone(db.get(UserMfa, 2))
            self.assertEqual(db.query(UserPasskey).count(), 0)
        self.assertEqual(self.actions(), ["turned_off", "sessions_ended", "two_step_cleared"])
        with self.Session() as db:
            entry = db.query(StaffAccessLog).filter(StaffAccessLog.action == "turned_off").one()
            self.assertEqual(entry.actor_user_id, 1)

    def test_turning_back_on_never_revives_an_old_session(self):
        old = TestClient(app, follow_redirects=False)
        self.login(old, "sample-tech")
        cookie = dict(old.cookies)
        self.login(self.owner, "sample-owner")
        self.owner.post("/settings/users/2/delete")
        self.owner.post("/settings/users/2/activate")
        stale = TestClient(app, follow_redirects=False, cookies=cookie)
        self.assertEqual(stale.get("/my-day").headers["location"], "/login")
        self.assertEqual(self.login(self.tech, "sample-tech").headers["location"], "/my-day")
        self.assertEqual(self.tech.get("/my-day").status_code, 200)
        self.assertIn("turned_on", self.actions())

    def test_session_is_refused_even_where_the_page_gate_does_not_run(self):
        from fastapi import HTTPException
        from app.auth import get_current_user
        self.login(self.tech, "sample-tech")
        with self.Session() as db:
            staff_access.end_sessions(db, 2)
            db.commit()

        class FakeRequest:
            session = {"user_id": 2, "login_at": 0.0}
        with self.Session() as db, self.assertRaises(HTTPException) as caught:
            get_current_user(FakeRequest(), db)
        self.assertEqual(caught.exception.status_code, 401)

    def test_unused_staff_login_turns_off_at_sign_in(self):
        self.give_tech_two_step()
        self.set_last_seen(2, 31)
        page = self.login(self.tech, "sample-tech")
        self.assertEqual(page.status_code, 200)
        self.assertIn("turned off because it went unused", page.text)
        with self.Session() as db:
            self.assertFalse(db.get(User, 2).is_active)
            self.assertIsNone(db.get(UserMfa, 2))
            entry = db.query(StaffAccessLog).filter(StaffAccessLog.action == "auto_off").one()
            self.assertIsNone(entry.actor_user_id)
            self.assertIn("30 days", entry.detail)

    def test_wrong_password_on_an_unused_login_changes_nothing(self):
        self.set_last_seen(2, 31)
        self.tech.post("/login", data={"username": "sample-tech", "password": "not-the-password"})
        with self.Session() as db:
            self.assertTrue(db.get(User, 2).is_active)

    def test_unused_login_with_an_open_session_is_turned_off_on_the_next_page(self):
        self.login(self.tech, "sample-tech")
        self.set_last_seen(2, 31)
        self.assertEqual(self.tech.get("/my-day").headers["location"], "/login")
        with self.Session() as db:
            self.assertFalse(db.get(User, 2).is_active)

    def test_owner_login_never_turns_off(self):
        self.set_last_seen(1, 400)
        self.assertEqual(self.login(self.owner, "sample-owner").headers["location"], "/dashboard")
        with self.Session() as db:
            self.assertTrue(db.get(User, 1).is_active)

    def test_recently_used_login_stays_on_and_zero_days_means_never(self):
        self.set_last_seen(2, 29)
        self.assertEqual(self.login(self.tech, "sample-tech").headers["location"], "/my-day")
        self.set_last_seen(2, 400)
        with patch.dict(os.environ, {"STAFF_IDLE_DAYS": "0"}):
            self.assertEqual(self.tech.get("/my-day").status_code, 200)

    def test_sweep_turns_off_idle_logins_and_starts_the_clock_for_new_ones(self):
        with self.Session() as db:
            db.add(User(id=3, username="sample-office", password_hash=hash_password(PASSWORD), role="office"))
            db.commit()
        self.set_last_seen(2, 45)
        with self.Session() as db:
            self.assertEqual(staff_access.sweep(db), [2])
        with self.Session() as db:
            self.assertFalse(db.get(User, 2).is_active)
            self.assertTrue(db.get(User, 3).is_active)  # never seen before: counting starts now
            self.assertIsNotNone(db.get(StaffAccess, 3).last_seen_at)
            self.assertTrue(db.get(User, 1).is_active)

    def test_first_page_load_saves_the_start_of_the_clock(self):
        self.login(self.tech, "sample-tech")
        staff_access._last_sweep[0] = 1e12  # no sweep: the page gate alone must save it
        with patch("app.staff_access.time.monotonic", return_value=1e12 + 1):
            self.tech.get("/my-day")
        with self.Session() as db:
            self.assertIsNotNone(db.get(StaffAccess, 2))

    def test_page_loads_save_last_used(self):
        self.login(self.tech, "sample-tech")
        self.tech.get("/my-day")
        with self.Session() as db:
            self.assertIsNotNone(db.get(StaffAccess, 2).last_seen_at)

    def test_turned_off_while_typing_the_code_cannot_finish(self):
        with self.Session() as db:
            db.add(UserMfa(user_id=2, secret_encrypted="made-up", recovery_hashes="[]",
                           confirmed_at=staff_access.utc_now()))
            db.commit()
        self.assertEqual(self.login(self.tech, "sample-tech").headers["location"], "/login/verify")
        with self.Session() as db:
            staff_access.switch_off(db, db.get(User, 2), 1)
            db.commit()
        self.assertEqual(self.tech.get("/login/verify").headers["location"], "/login")

    def test_password_reset_and_new_login_are_logged(self):
        self.give_tech_two_step()
        self.login(self.owner, "sample-owner")
        self.owner.post("/settings/users/2/reset-password", data={"new_password": "another-made-up-pass"})
        self.owner.post("/settings/users/create", data={"username": "sample-new", "password": "another-made-up-pass",
                                                        "role": "tech"})
        self.assertEqual(self.actions(2), ["password_reset", "two_step_cleared"])
        with self.Session() as db:
            new = db.query(User).filter(User.username == "sample-new").one()
            self.assertEqual(self.actions(new.id), ["created"])
            self.assertIsNotNone(db.get(StaffAccess, new.id).last_seen_at)

    def test_settings_shows_last_used_and_access_changes(self):
        self.login(self.tech, "sample-tech")
        self.tech.get("/my-day")
        self.login(self.owner, "sample-owner")
        self.owner.post("/settings/users/2/delete")
        page = self.owner.get("/settings")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Last used", page.text)
        self.assertIn("Access changes", page.text)
        self.assertIn("Turned off by owner", page.text)
        self.assertIn("unused for 30 days turn off on their own", page.text)

    def test_missing_tables_never_lock_anyone_out(self):
        StaffAccessLog.__table__.drop(self.engine)
        StaffAccess.__table__.drop(self.engine)
        self.assertEqual(self.login(self.tech, "sample-tech").headers["location"], "/my-day")
        self.assertEqual(self.tech.get("/my-day").status_code, 200)
        self.login(self.owner, "sample-owner")
        self.assertEqual(self.owner.post("/settings/users/2/delete").headers["location"], "/settings?user_saved=off")
        self.assertEqual(self.tech.get("/my-day").headers["location"], "/login")  # the off switch still works


if __name__ == "__main__":
    unittest.main()
