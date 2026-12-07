"""Test copy remembers the staff login (Dec 7): Jae had to type the code and sign in again after every update.

Cause: each restart saved a fresh hash of the test owner password, and every sign-in is tied to the stored
hash, so a redeploy signed everyone out. The code cookie also ran out after 7 days.
Outcome checked: sign in once, restart the copy, open the dashboard again, still signed in. Made-up data only."""
import os
import unittest
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import PREVIEW_COOKIE, app
from app.models import User

PASSWORD = "made-up-test-only-value-1"
PREVIEW = {"PUBLIC_PREVIEW_MODE": "true", "PREVIEW_ACCESS_CODE": "made-up-code", "RAILWAY_ENVIRONMENT_NAME": "preview",
           "RAILWAY_PROJECT_ID": "other", "PREVIEW_OWNER_PASSWORD": PASSWORD}


class TestCopyStaysSignedIn(unittest.TestCase):
    def setUp(self):
        from app import preview_seed
        self.seed_module = preview_seed
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()
        app.dependency_overrides[get_db] = override
        self.read_only = app.state.read_only
        app.state.read_only = False

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        app.state.read_only = self.read_only

    def restart(self):
        """What a redeploy does on startup."""
        with patch.object(self.seed_module, "SessionLocal", self.Session), patch.object(self.seed_module, "engine", self.engine):
            return self.seed_module.seed()

    def owner_hash(self):
        with self.Session() as db:
            return db.query(User).filter(User.username == "preview-owner").one().password_hash

    def test_restart_keeps_the_stored_password_hash(self):
        with patch.dict(os.environ, PREVIEW):
            self.assertTrue(self.restart())
            first = self.owner_hash()
            self.assertFalse(self.restart())
            self.assertEqual(self.owner_hash(), first)
            with patch.dict(os.environ, {"PREVIEW_OWNER_PASSWORD": "made-up-test-only-value-2"}):
                self.restart()  # a changed test password is still saved, and signs old sessions out
            self.assertNotEqual(self.owner_hash(), first)

    def test_sign_in_once_then_restart_still_signed_in(self):
        with patch.dict(os.environ, PREVIEW):
            self.restart()
            client = TestClient(app, follow_redirects=False, base_url="https://testserver")
            self.assertEqual(client.get("/login").headers["location"], "/preview-access?next=/login")
            entered = client.post("/preview-access", data={"code": "made-up-code", "next": "/login"})
            self.assertEqual(entered.status_code, 303)
            self.assertIn("Max-Age=2592000", entered.headers["set-cookie"])  # 30 days, was 7
            login = client.get("/login")
            self.assertIn('name="remember" value="on" checked', login.text)  # ticked for you on a test copy
            signed_in = client.post("/login", data={"username": "preview-owner", "password": PASSWORD, "remember": "on"})
            self.assertEqual(signed_in.status_code, 302)
            self.assertEqual(client.get("/dashboard").status_code, 200)

            self.restart()  # a redeploy
            fresh = TestClient(app, follow_redirects=False, base_url="https://testserver", cookies=client.cookies)
            page = fresh.get("/dashboard")
            self.assertEqual(page.status_code, 200)  # no code page, no sign-in page
            self.assertIn(PREVIEW_COOKIE, page.headers.get("set-cookie", ""))  # code renewed on each visit

    def test_wrong_code_and_no_login_still_kept_out(self):
        with patch.dict(os.environ, PREVIEW):
            self.restart()
            client = TestClient(app, follow_redirects=False, base_url="https://testserver")
            self.assertEqual(client.post("/preview-access", data={"code": "wrong", "next": "/login"}).status_code, 403)
            self.assertEqual(client.get("/dashboard").headers["location"], "/preview-access")
            client.post("/preview-access", data={"code": "made-up-code", "next": "/login"})
            self.assertNotEqual(client.get("/dashboard").status_code, 200)  # the code alone doesn't sign anyone in

    def test_live_login_box_not_ticked(self):
        with patch.dict(os.environ, {"PUBLIC_PREVIEW_MODE": "", "PREVIEW_ACCESS_CODE": ""}):
            client = TestClient(app, follow_redirects=False, base_url="https://testserver")
            page = client.get("/login")
            self.assertEqual(page.status_code, 200)
            self.assertIn('name="remember" value="on" />', page.text)
            self.assertNotIn(PREVIEW_COOKIE, page.headers.get("set-cookie", ""))


if __name__ == "__main__":
    unittest.main()
