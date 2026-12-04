"""Required two-step login, passkeys, and the passkey check on the money pages.

A small software authenticator below makes real WebAuthn replies, so the library's checks run for real.
"""
import hashlib
import json
import os
import struct
import time
import unittest
from unittest.mock import patch

import fixture_environment  # noqa: F401
import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import User
from app.passkeys import UserPasskey, b64url, from_b64url
from app.security import UserMfa, limiter

PASSWORD = "made-up-password-only"
ORIGIN = "http://testserver"
REQUIRED = {"REQUIRE_TWO_STEP": "true", "PASSKEY_FOR_MONEY": "true"}


class SoftKey:
    """Acts like Face ID / Touch ID: makes a key pair and signs sign-in challenges."""

    def __init__(self, rp_id="testserver", origin=ORIGIN):
        self.rp_id, self.origin = rp_id, origin
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = os.urandom(16)
        self.count = 0

    def _client_data(self, kind, challenge, origin=None):
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin or self.origin,
                           "crossOrigin": False}).encode()

    def create(self, options):
        numbers = self.private.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")})
        auth = (hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x45]) + struct.pack(">I", 0)
                + bytes(16) + struct.pack(">H", len(self.credential_id)) + self.credential_id + cose)
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        cid = b64url(self.credential_id)
        return {"id": cid, "rawId": cid, "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": b64url(self._client_data("webauthn.create", options["challenge"])),
                             "attestationObject": b64url(attestation), "transports": ["internal"]}}

    def get(self, options, origin=None):
        self.count += 1
        auth = hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x05]) + struct.pack(">I", self.count)
        client = self._client_data("webauthn.get", options["challenge"], origin)
        signature = self.private.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        cid = b64url(self.credential_id)
        return {"id": cid, "rawId": cid, "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": b64url(client), "authenticatorData": b64url(auth),
                             "signature": b64url(signature), "userHandle": None}}


class PasskeyFlowTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, REQUIRED)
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
        self.client = TestClient(app, follow_redirects=False)

    def login(self, username="sample-owner"):
        return self.client.post("/login", data={"username": username, "password": PASSWORD})

    def add_passkey(self, key=None, name="Test phone"):
        key = key or SoftKey()
        options = self.client.post("/settings/passkeys/register/options").json()
        reply = self.client.post("/settings/passkeys/register", json={"credential": key.create(options), "name": name})
        return key, reply

    def passkey_login(self, key, origin=None):
        options = self.client.post("/login/passkey/options").json()
        return self.client.post("/login/passkey", json={"credential": key.get(options, origin)})

    def test_password_alone_must_set_up_a_second_step(self):
        self.assertEqual(self.login().headers["location"], "/settings/security?setup=1")
        self.assertEqual(self.client.get("/dashboard").headers["location"], "/settings/security?setup=1")
        page = self.client.get("/settings/security?setup=1")
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="setup-needed"', page.text)

    def test_tech_must_set_up_too_and_can_add_a_passkey(self):
        self.login("sample-tech")
        self.assertEqual(self.client.get("/my-day").headers["location"], "/settings/security?setup=1")
        _, reply = self.add_passkey()
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertNotEqual(self.client.get("/my-day").headers.get("location"), "/settings/security?setup=1")

    def test_added_passkey_signs_in_and_opens_money_pages(self):
        self.login()
        key, reply = self.add_passkey()
        self.assertEqual(reply.json()["next"], "/settings/security?added=1")
        with self.Session() as db:
            stored = db.query(UserPasskey).one()
            self.assertEqual(stored.name, "Test phone")
            self.assertEqual(from_b64url(stored.credential_id), key.credential_id)
        self.client.get("/logout")
        self.assertEqual(self.login().headers["location"], "/login/verify")
        verify = self.client.get("/login/verify")
        self.assertIn('data-passkey="login"', verify.text)
        self.assertNotIn('action="/login/verify"', verify.text)  # no app codes set up, so no code box
        done = self.passkey_login(key)
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual(done.json()["next"], "/dashboard")
        self.assertFalse(str(self.client.get("/finance/").headers.get("location", "")).startswith("/settings/passkeys/confirm"))

    def test_money_pages_ask_again_after_the_window(self):
        self.login()
        key, _ = self.add_passkey()
        later = time.time() + 16 * 60
        with patch("app.passkeys.time.time", return_value=later):
            gone = self.client.get("/finance/?view=month")
        self.assertEqual(gone.headers["location"], "/settings/passkeys/confirm?next=%2Ffinance%2F%3Fview%3Dmonth")
        page = self.client.get("/settings/passkeys/confirm?next=/finance")
        self.assertIn('data-passkey="confirm"', page.text)
        options = self.client.post("/settings/passkeys/confirm/options").json()
        done = self.client.post("/settings/passkeys/confirm", json={"credential": key.get(options), "next": "/finance?view=month"})
        self.assertEqual(done.json()["next"], "/finance?view=month")

    def test_confirm_never_sends_to_another_site(self):
        self.login()
        key, _ = self.add_passkey()
        options = self.client.post("/settings/passkeys/confirm/options").json()
        done = self.client.post("/settings/passkeys/confirm", json={"credential": key.get(options), "next": "https://example.com/x"})
        self.assertEqual(done.json()["next"], "/finance")

    def test_wrong_site_replay_and_unknown_keys_fail(self):
        self.login()
        key, _ = self.add_passkey()
        self.client.get("/logout")
        self.login()
        self.assertEqual(self.passkey_login(key, origin="https://evil.example").status_code, 401)
        self.assertEqual(self.passkey_login(SoftKey()).status_code, 401)
        options = self.client.post("/login/passkey/options").json()
        reply = key.get(options)
        self.assertEqual(self.client.post("/login/passkey", json={"credential": reply}).status_code, 200)
        self.client.get("/logout")
        self.login()
        self.assertEqual(self.client.post("/login/passkey", json={"credential": reply}).status_code, 401)  # old challenge

    def test_no_passkey_means_money_pages_point_to_setup(self):
        self.login()
        with self.Session() as db:  # an authenticator app counts as the second step for signing in
            db.add(UserMfa(user_id=1, secret_encrypted="x", recovery_hashes="[]", confirmed_at=__import__("datetime").datetime.now()))
            db.commit()
        self.assertEqual(self.client.get("/finance/").headers["location"], "/settings/passkeys/confirm?next=%2Ffinance%2F")
        self.assertIn('id="add-passkey-first"', self.client.get("/settings/passkeys/confirm?next=/finance").text)

    def test_last_second_step_cannot_be_removed(self):
        self.login()
        self.add_passkey()
        with self.Session() as db:
            passkey_id = db.query(UserPasskey).one().id
        self.assertEqual(self.client.post(f"/settings/passkeys/{passkey_id}/remove").headers["location"], "/settings/security?error=last")
        self.add_passkey(name="Laptop")
        self.assertEqual(self.client.post(f"/settings/passkeys/{passkey_id}/remove").headers["location"], "/settings/security?removed=1")

    def test_cannot_remove_someone_elses_passkey(self):
        self.login("sample-tech")
        self.add_passkey()
        self.add_passkey(name="Second")
        with self.Session() as db:
            passkey_id = db.query(UserPasskey).first().id
        self.client.get("/logout")
        self.login()
        self.add_passkey(name="Owner phone")
        self.client.post(f"/settings/passkeys/{passkey_id}/remove")
        with self.Session() as db:
            self.assertEqual(db.query(UserPasskey).filter(UserPasskey.user_id == 2).count(), 2)

    def test_switches_off_bring_back_password_only(self):
        with patch.dict(os.environ, {"REQUIRE_TWO_STEP": "false", "PASSKEY_FOR_MONEY": "false"}):
            self.assertEqual(self.login().headers["location"], "/dashboard")
            self.assertFalse(str(self.client.get("/finance/").headers.get("location", "")).startswith("/settings/passkeys/confirm"))


if __name__ == "__main__":
    unittest.main()
