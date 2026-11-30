"""Test copies that need no code or password: one-tap test logins, only in preview mode."""
import os
import unittest
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import User

PREVIEW = {"PUBLIC_PREVIEW_MODE": "true", "PREVIEW_ACCESS_CODE": "made-up-code", "RAILWAY_ENVIRONMENT_NAME": "preview",
           "RAILWAY_PROJECT_ID": "other"}
OPEN = {**PREVIEW, "PREVIEW_OPEN_ACCESS": "true"}


class PreviewOpenAccess(unittest.TestCase):
    def setUp(self):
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
        with self.Session() as db:
            db.add(User(username="preview-owner", password_hash=hash_password("not-used-in-tests-1"), role="owner", is_active=True))
            db.add(User(username="old-tech", password_hash=hash_password("not-used-in-tests-2"), role="tech", is_active=False))
            db.commit()
        self.read_only = app.state.read_only
        app.state.read_only = False
        self.client = TestClient(app, follow_redirects=False, base_url="https://testserver")

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        app.state.read_only = self.read_only

    def test_off_by_default_even_in_preview(self):
        with patch.dict(os.environ, PREVIEW):
            self.assertEqual(self.client.get("/site/").headers["location"], "/preview-access?next=/site/")
            self.assertEqual(self.client.post("/preview-signin", data={"user_id": "1"}).status_code, 303)
            self.assertEqual(self.client.post("/preview-signin", data={"user_id": "1"}).headers["location"], "/preview-access")

    def test_never_in_production(self):
        with patch.dict(os.environ, {**OPEN, "RAILWAY_ENVIRONMENT_NAME": "production"}):
            self.assertEqual(self.client.post("/preview-signin", data={"user_id": "1"}).status_code, 404)
            self.assertNotIn("preview-signin", self.client.get("/login").text)

    def test_open_test_copy_needs_nothing_typed(self):
        with patch.dict(os.environ, OPEN):
            self.assertEqual(self.client.get("/site/").status_code, 200)
            login = self.client.get("/login")
            self.assertIn("preview-owner", login.text)
            self.assertNotIn("old-tech", login.text)  # inactive logins aren't offered
            response = self.client.post("/preview-signin", data={"user_id": "1"})
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/dashboard")
            self.assertEqual(self.client.get("/dashboard").status_code, 200)

    def test_inactive_or_unknown_login_refused(self):
        with patch.dict(os.environ, OPEN):
            self.assertEqual(self.client.post("/preview-signin", data={"user_id": "2"}).status_code, 404)
            self.assertEqual(self.client.post("/preview-signin", data={"user_id": "99"}).status_code, 404)


class OpenSeed(unittest.TestCase):
    def test_open_copy_seeds_without_a_password(self):
        from app import preview_seed
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Session = sessionmaker(bind=engine)
        env = {k: v for k, v in OPEN.items()}
        with patch.dict(os.environ, env), patch.dict(os.environ, {"PREVIEW_OWNER_PASSWORD": ""}), \
                patch.object(preview_seed, "SessionLocal", Session), patch.object(preview_seed, "engine", engine):
            self.assertTrue(preview_seed.seed())
            self.assertFalse(preview_seed.seed())  # already seeded; the random password is left alone
        with Session() as db:
            self.assertEqual(db.query(User).filter(User.username == "preview-owner").count(), 1)

    def test_restart_with_the_same_password_keeps_owner_signed_in(self):
        from app import preview_seed
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Session = sessionmaker(bind=engine)
        same = "made-up-test-only-value-1"
        with patch.dict(os.environ, {**PREVIEW, "PREVIEW_OWNER_PASSWORD": same}), \
                patch.object(preview_seed, "SessionLocal", Session), patch.object(preview_seed, "engine", engine):
            self.assertTrue(preview_seed.seed())
            with Session() as db:
                first = db.query(User).filter(User.username == "preview-owner").one().password_hash
            self.assertFalse(preview_seed.seed())  # a restart: same password, so the stored hash (and sign-ins) stay
            with Session() as db:
                self.assertEqual(db.query(User).filter(User.username == "preview-owner").one().password_hash, first)
            with patch.dict(os.environ, {"PREVIEW_OWNER_PASSWORD": "made-up-test-only-value-2"}):
                self.assertFalse(preview_seed.seed())
            with Session() as db:
                self.assertNotEqual(db.query(User).filter(User.username == "preview-owner").one().password_hash, first)

    def test_closed_preview_still_needs_its_password(self):
        from app import preview_seed
        with patch.dict(os.environ, {**PREVIEW, "PREVIEW_OWNER_PASSWORD": ""}):
            self.assertFalse(preview_seed.seed())


if __name__ == "__main__":
    unittest.main()
