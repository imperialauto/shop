"""Live pulse (server-sent events) and phone alerts (Web Push). Made-up data, private database, no network."""
import base64
import hashlib
import hmac
import json
import os
import struct
import time
import unittest
from unittest import mock

import fixture_environment  # noqa: F401
import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import live_pulse, notifications, web_push
from app.auth import hash_password
from app.database import Base, get_db
from app.dispatch_model import DispatchItem
from app.main import app
from app.models import Customer, Invoice, JobDeposit, LineItem, Payment, RepairOrder, User, Vehicle
from app.permissions import allowed
from app.push_model import PushKey, PushSubscription
from app.routes import app_live

PASSWORD = "fixture-password-1"
ORIGIN = {"Origin": "http://testserver"}


def unb64u(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def receiver():
    """A made-up phone: its private key, and the p256dh / auth it would hand the page."""
    key = ec.generate_private_key(ec.SECP256R1())
    return key, b64u(web_push.public_bytes(key)), b64u(os.urandom(16))


def decrypt(body: bytes, ua_private, auth: str) -> bytes:
    """RFC 8291 from the phone's side, written out on its own so it checks the sender, not itself."""
    salt, rs, idlen = body[:16], struct.unpack("!I", body[16:20])[0], body[20]
    as_public = body[21:21 + idlen]
    ciphertext = body[21 + idlen:]
    assert rs == 4096 and len(ciphertext) <= rs

    def hmac256(key, data):
        return hmac.new(key, data, hashlib.sha256).digest()
    ua_public = web_push.public_bytes(ua_private)
    shared = ua_private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
    ikm = hmac256(hmac256(unb64u(auth), shared), b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    prk = hmac256(salt, ikm)
    cek = hmac256(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = hmac256(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    plain = AESGCM(cek).decrypt(nonce, ciphertext, None).rstrip(b"\x00")
    assert plain.endswith(b"\x02"), "last record must end with the 0x02 delimiter"
    return plain[:-1]


def vapid_env():
    public, private = web_push.new_key_pair()
    return {"VAPID_PUBLIC_KEY": public, "VAPID_PRIVATE_KEY": private, "VAPID_SUBJECT": "mailto:test@example.com"}


class CryptoTests(unittest.TestCase):
    def test_encryption_round_trips_through_an_independent_decrypt(self):
        key, p256dh, auth = receiver()
        message = json.dumps({"title": "Hi", "body": "Made-up", "url": "/dashboard", "tag": "t"}).encode()
        body = web_push.encrypt(message, p256dh, auth)
        self.assertEqual(decrypt(body, key, auth), message)
        self.assertNotEqual(web_push.encrypt(message, p256dh, auth)[:16], body[:16])  # fresh salt each time

    def test_rfc8291_appendix_a_vector(self):
        # The worked example in RFC 8291 Appendix A: same keys and salt must give the same bytes.
        ua_private = ec.derive_private_key(int.from_bytes(unb64u("q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"), "big"),
                                           ec.SECP256R1())
        as_private = ec.derive_private_key(int.from_bytes(unb64u("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"),
                                           ec.SECP256R1())
        auth = "BTBZMqHH6r4Tts7J_aSIgg"
        p256dh = b64u(web_push.public_bytes(ua_private))
        body = web_push.encrypt(b"When I grow up, I want to be a watermelon", p256dh, auth,
                                salt=unb64u("DGv6ra1nlYgDCS1FRnbzlw"), sender_key=as_private)
        self.assertEqual(b64u(body),
                         "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")
        self.assertEqual(decrypt(body, ua_private, auth), b"When I grow up, I want to be a watermelon")

    def test_vapid_jwt_signature_verifies(self):
        with mock.patch.dict(os.environ, vapid_env()):
            cfg = web_push.config()
            self.assertIsNotNone(cfg)
            endpoint = "https://fcm.googleapis.com/fcm/send/made-up"
            header = web_push.vapid_header(endpoint, cfg, now=1_000_000)
            self.assertTrue(header.startswith("vapid t="))
            token, k = header[len("vapid t="):].split(", k=")
            self.assertEqual(k, os.environ["VAPID_PUBLIC_KEY"])
            head, claims, sig = token.split(".")
            self.assertEqual(json.loads(unb64u(head)), {"typ": "JWT", "alg": "ES256"})
            body = json.loads(unb64u(claims))
            self.assertEqual(body["aud"], "https://fcm.googleapis.com")
            self.assertEqual(body["exp"], 1_000_000 + 12 * 3600)
            self.assertEqual(body["sub"], "mailto:test@example.com")
            raw = unb64u(sig)
            self.assertEqual(len(raw), 64)
            public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64u(k))
            der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
            public.verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))  # raises if wrong

    def test_push_is_off_without_or_with_mismatched_keys(self):
        with mock.patch.dict(os.environ, {"VAPID_PUBLIC_KEY": "", "VAPID_PRIVATE_KEY": "", "VAPID_SUBJECT": ""}):
            self.assertFalse(web_push.enabled())
        env = vapid_env()
        env["VAPID_PUBLIC_KEY"] = web_push.new_key_pair()[0]
        with mock.patch.dict(os.environ, env):
            self.assertFalse(web_push.enabled())

    def test_only_known_push_services_and_scrubbed_text(self):
        self.assertTrue(web_push.endpoint_ok("https://web.push.apple.com/QGx"))
        self.assertTrue(web_push.endpoint_ok("https://updates.push.services.mozilla.com/wpush/v2/x"))
        for bad in ("http://fcm.googleapis.com/x", "https://evil.example/x", "https://fcm.googleapis.com.evil.example/",
                    "https://user@fcm.googleapis.com/x", "https://fcm.googleapis.com:8443/x", "https://169.254.169.254/"):
            self.assertFalse(web_push.endpoint_ok(bad), bad)
        p = web_push.payload("Needs you: Pat", "Call me at (602) 555-0100 or +16025550100, pat@example.com. Owes $1,234.56",
                             "//evil.example", "q 1")
        self.assertNotIn("555", p["body"])
        self.assertNotIn("@", p["body"])
        self.assertIn("$1,234.56", p["body"])
        self.assertEqual(p["url"], "/dashboard")
        self.assertEqual(set(p), {"title", "body", "url", "tag"})


class LivePushRouteTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = override
        self.read_only = app.state.read_only
        app.state.read_only = False
        web_push.session_factory = self.Session
        live_pulse.session_factory = self.Session
        live_pulse.reset()
        web_push._table_ok[:] = [None, False]
        web_push.forget_stored_key()
        web_push._sync = True
        self.sent = []

        def handler(request):
            self.sent.append(request)
            return httpx.Response(201)
        web_push._transport = httpx.MockTransport(handler)
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            db.add(User(id=2, username="desk", password_hash=hash_password(PASSWORD), role="office"))
            db.add(User(id=3, username="wrench", password_hash=hash_password(PASSWORD), role="tech"))
            customer = Customer(first_name="Pat", last_name="Sample", phone="+16025550100")
            db.add(customer)
            db.flush()
            vehicle = Vehicle(customer_id=customer.id, year=2016, make="Ford", model="Focus")
            db.add(vehicle)
            db.flush()
            order = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status="in_progress",
                                public_token="made-up-token")
            db.add(order)
            db.flush()
            db.add(Invoice(repair_order_id=order.id, subtotal=100, tax_rate=0, tax_amount=0, total=100, status="sent"))
            db.commit()
            self.job, self.customer = order.id, customer.id
        self.pulse_limits = (app_live.TICK_SECONDS, app_live.MAX_SECONDS, live_pulse.SHARED_SECONDS)

    def tearDown(self):
        app_live.TICK_SECONDS, app_live.MAX_SECONDS, live_pulse.SHARED_SECONDS = self.pulse_limits
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        web_push.session_factory = None
        live_pulse.session_factory = None
        live_pulse.reset()
        web_push._transport = None
        web_push._sync = False
        web_push._table_ok[:] = [None, False]
        web_push.forget_stored_key()
        notifications._count_cache.clear()
        self.engine.dispose()

    def login(self, name):
        client = TestClient(app, follow_redirects=False)
        client.post("/login", data={"username": name, "password": PASSWORD})
        return client

    def subscribe(self, client, endpoint="https://fcm.googleapis.com/fcm/send/made-up-1"):
        key, p256dh, auth = receiver()
        r = client.post("/app/push/subscribe", headers=ORIGIN,
                        json={"endpoint": endpoint, "expirationTime": None, "keys": {"p256dh": p256dh, "auth": auth}})
        return r, key, auth

    # ── Pulse ────────────────────────────────────────────────────────────────

    def read_pulse(self, client, seconds=0.35):
        app_live.TICK_SECONDS, app_live.MAX_SECONDS, live_pulse.SHARED_SECONDS = 0.05, seconds, 0.0
        r = client.get("/app/pulse", headers={"Accept": "text/event-stream"})
        events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
        return r, events

    def test_pulse_needs_sign_in(self):
        r = TestClient(app, follow_redirects=False).get("/app/pulse", headers={"Accept": "text/event-stream"})
        self.assertEqual(r.status_code, 401)

    def test_pulse_streams_bell_and_signature_once_until_something_changes(self):
        client = self.login("owner")
        with mock.patch.object(notifications, "bell_count", return_value=3):
            r, events = self.read_pulse(client)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/event-stream"))
        self.assertIn("retry: ", r.text)
        self.assertEqual(len(events), 1)  # nothing changed, so only the first state
        self.assertEqual(events[0]["bell"], 3)
        self.assertEqual(set(events[0]), {"bell", "sig"})
        first = events[0]["sig"]
        with self.Session() as db:
            db.add(Payment(invoice_id=1, amount=50, method="cash"))
            db.commit()
        with mock.patch.object(notifications, "bell_count", return_value=3):
            _, events = self.read_pulse(client)
        self.assertNotEqual(events[0]["sig"], first)

    def test_pulse_signature_moves_on_each_thing_the_owner_cares_about(self):
        live_pulse.SHARED_SECONDS = 0.0
        sigs = [live_pulse.shop_signature()]
        with self.Session() as db:
            db.add(DispatchItem(quo_conversation_id="c1", customer_phone="+16025550100", last_message_id="m1",
                                status="needs_owner"))
            db.commit()
            sigs.append(live_pulse.shop_signature())
            from app.models import Communication
            db.add(Communication(customer_id=self.customer, direction="inbound", body="made-up"))
            db.commit()
            sigs.append(live_pulse.shop_signature())
            db.add(LineItem(repair_order_id=self.job, description="Labor", approval="pending"))
            db.commit()
            sigs.append(live_pulse.shop_signature())  # a new pending line alone is not a decision...
            line = db.query(LineItem).one()
            from datetime import datetime, timezone
            line.approval, line.decided_at = "approved", datetime.now(timezone.utc)
            db.commit()
            sigs.append(live_pulse.shop_signature())
        self.assertEqual(sigs[2], sigs[3])  # ...so it doesn't move the signature
        self.assertEqual(len({sigs[0], sigs[1], sigs[2], sigs[4]}), 4)

    def test_tech_can_open_the_pulse(self):
        self.assertTrue(allowed("tech", "GET", "/app/pulse"))
        self.assertTrue(allowed("office", "GET", "/app/pulse"))
        self.assertTrue(allowed("tech", "POST", "/app/push/subscribe"))
        self.assertFalse(allowed("tech", "POST", "/app/push/other"))
        client = self.login("wrench")
        r, events = self.read_pulse(client, 0.1)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(events[0]["bell"], 0)

    # ── Push routes ──────────────────────────────────────────────────────────

    def test_push_off_without_keys(self):
        client = self.login("owner")
        with mock.patch.dict(os.environ, {"VAPID_PUBLIC_KEY": "", "VAPID_PRIVATE_KEY": "", "VAPID_SUBJECT": ""}):
            self.assertEqual(client.get("/app/push/key").status_code, 404)
            r, _, _ = self.subscribe(client)
            self.assertEqual(r.status_code, 404)
            page = client.get("/settings")
        # No key settings, but the server can make its own key: the owner gets the Set Up button.
        self.assertIn("Set Up Phone Alerts", page.text)
        self.assertNotIn("data-push-on", page.text)
        self.assertIn("Home Screen", page.text)

    def test_subscribe_test_and_unsubscribe(self):
        client = self.login("owner")
        with mock.patch.dict(os.environ, vapid_env()):
            key = client.get("/app/push/key").json()["key"]
            self.assertEqual(key, os.environ["VAPID_PUBLIC_KEY"])
            self.assertIn("data-push-on", client.get("/settings").text)
            r, device, auth = self.subscribe(client)
            self.assertEqual(r.status_code, 200, r.text)
            r = client.post("/app/push/test", headers=ORIGIN)
            self.assertEqual(r.json()["sent"], 1)
            self.assertEqual(len(self.sent), 1)
            request = self.sent[0]
            self.assertEqual(request.headers["content-encoding"], "aes128gcm")
            self.assertTrue(request.headers["authorization"].startswith("vapid t="))
            self.assertIn("ttl", request.headers)
            message = json.loads(decrypt(request.content, device, auth))
            self.assertEqual(set(message), {"title", "body", "url", "tag"})
            r = client.post("/app/push/unsubscribe", headers=ORIGIN, json={"endpoint": "https://fcm.googleapis.com/fcm/send/made-up-1"})
            self.assertEqual(r.json()["removed"], 1)
        with self.Session() as db:
            self.assertEqual(db.query(PushSubscription).count(), 0)

    def test_subscribe_refuses_other_hosts_cross_site_and_read_only(self):
        client = self.login("owner")
        with mock.patch.dict(os.environ, vapid_env()):
            r, _, _ = self.subscribe(client, "https://evil.example/collect")
            self.assertEqual(r.status_code, 400)
            _, p256dh, auth = receiver()
            r = client.post("/app/push/subscribe", headers={"Origin": "https://evil.example"},
                            json={"endpoint": "https://fcm.googleapis.com/x", "keys": {"p256dh": p256dh, "auth": auth}})
            self.assertEqual(r.status_code, 403)
            app.state.read_only = True
            r, _, _ = self.subscribe(client)
            self.assertEqual(r.status_code, 503)
            self.assertEqual(TestClient(app).post("/app/push/test", headers=ORIGIN).status_code, 503)
        app.state.read_only = False
        anon = TestClient(app, follow_redirects=False)
        with mock.patch.dict(os.environ, vapid_env()):
            r, _, _ = self.subscribe(anon)
            self.assertEqual(r.status_code, 401)

    def test_gone_device_is_switched_off(self):
        client = self.login("owner")
        web_push._transport = httpx.MockTransport(lambda request: httpx.Response(410))
        with mock.patch.dict(os.environ, vapid_env()):
            self.subscribe(client)
            r = client.post("/app/push/test", headers=ORIGIN)
            self.assertEqual(r.json()["gone"], 1)
        with self.Session() as db:
            self.assertIsNotNone(db.query(PushSubscription).one().disabled_at)

    # ── Hooks ────────────────────────────────────────────────────────────────

    def received(self, device, auth):
        return [json.loads(decrypt(r.content, device, auth)) for r in self.sent]

    def test_owner_devices_hear_about_queue_payments_bookings_and_answers(self):
        owner, desk = self.login("owner"), self.login("desk")
        with mock.patch.dict(os.environ, vapid_env()):
            _, device, auth = self.subscribe(owner)
            self.subscribe(desk, "https://fcm.googleapis.com/fcm/send/desk-device")  # office logins don't get shop alerts
            with self.Session() as db:
                db.add(DispatchItem(quo_conversation_id="c1", customer_phone="+16025550100", customer_id=self.customer,
                                    last_message_id="m1", status="needs_owner",
                                    summary="Asks if the Focus is ready, call 602-555-0100"))
                db.add(DispatchItem(quo_conversation_id="c2", customer_phone="+16025550101", last_message_id="m1",
                                    status="routine", summary="Routine, no alert"))
                db.commit()
            with self.Session() as db:
                db.add(Payment(invoice_id=1, amount=125.5, method="card"))
                db.add(Payment(invoice_id=1, amount=10, method="cash", reference="Deposit #4"))  # moved deposit: no alert
                db.add(JobDeposit(repair_order_id=self.job, amount=200, method="cash"))
                db.commit()
            with self.Session() as db:
                db.add(DispatchItem(quo_conversation_id=f"WEB{self.job}", customer_phone="", customer_id=self.customer,
                                    category="booking", last_message_id=f"web:{self.job}", status="routine",
                                    summary="Booked Oil change, Tue 9 AM."))
                db.add(DispatchItem(quo_conversation_id=f"WEB{self.job}-decision", customer_phone="", customer_id=self.customer,
                                    category="approval", last_message_id="web:d1", status="needs_owner",
                                    summary="Approved 1 of 2 items, $100.00."))
                db.commit()
            with self.Session() as db:  # a new text on the open item alerts again; an unrelated edit doesn't
                item = db.query(DispatchItem).filter_by(quo_conversation_id="c1").one()
                item.summary = "edited"
                db.commit()
                item.last_message_id = "m2"
                db.commit()
                routine = db.query(DispatchItem).filter_by(quo_conversation_id="c2").one()
                routine.status = "needs_owner"
                db.commit()
            with self.Session() as db:  # rolled back: nothing goes out
                db.add(Payment(invoice_id=1, amount=999, method="card"))
                db.flush()
                db.rollback()
        endpoints = {str(r.url) for r in self.sent}
        self.assertEqual(endpoints, {"https://fcm.googleapis.com/fcm/send/made-up-1"})
        got = self.received(device, auth)
        titles = [m["title"] for m in got]
        self.assertEqual(titles, ["Text from Pat Sample", "Payment recorded: $125.50", "Deposit recorded: $200.00",
                                  "New web booking: Pat Sample", "Pat Sample answered the estimate",
                                  "Text from Pat Sample", "Text from a new number"])
        self.assertNotIn("555", json.dumps(got))
        c1 = self.Session().query(DispatchItem).filter_by(quo_conversation_id="c1").one().id
        c2 = self.Session().query(DispatchItem).filter_by(quo_conversation_id="c2").one().id
        self.assertEqual(got[0]["url"], f"/dashboard/inbox?reply={c1}")  # a text opens that customer's reply sheet
        self.assertEqual(got[6]["url"], f"/dashboard/inbox?reply={c2}")
        self.assertTrue(got[0]["body"].startswith("Asks if the Focus is ready"))  # the customer's own words
        self.assertEqual(got[1]["url"], "/invoices/1")
        self.assertEqual(got[4]["url"], f"/ro/{self.job}")
        self.assertEqual(got[0]["tag"], got[5]["tag"])  # same item: the newer alert replaces the older one

    def test_staff_question_alerts_owner_and_the_answer_alerts_only_the_asker(self):
        owner, desk = self.login("owner"), self.login("desk")
        with self.Session() as db:
            db.get(User, 1).full_name, db.get(User, 2).full_name = "Jae Sample", "Julie Sample"
            db.commit()
        with mock.patch.dict(os.environ, dict(vapid_env(), IMPERIAL_TASKS_ENABLED="true")):
            _, owner_device, owner_auth = self.subscribe(owner)
            _, desk_device, desk_auth = self.subscribe(desk, "https://fcm.googleapis.com/fcm/send/desk-device")
            asked = desk.post("/questions/ask", data={"question": "Can I tell her Monday at 9? Call 602-555-0100",
                                                      "about": f"Job #{self.job} · Pat Sample",
                                                      "customer_waiting": "1", "back": f"/ro/{self.job}"})
            self.assertEqual(asked.status_code, 303)
            self.assertEqual(len(self.sent), 1)
            self.assertEqual(str(self.sent[0].url), "https://fcm.googleapis.com/fcm/send/made-up-1")
            self.assertEqual(self.sent[0].headers["Urgency"], "high")
            alert = json.loads(decrypt(self.sent[0].content, owner_device, owner_auth))
            self.assertEqual(alert["title"], f"Julie asked: Job #{self.job} · Pat Sample, customer waiting")
            self.assertIn("Monday at 9", alert["body"])
            self.assertNotIn("555", alert["body"])
            qid = int(asked.headers["location"].split("sent_q=")[1].split("#")[0])
            self.assertEqual(alert["url"], f"/questions#question-{qid}")

            self.assertEqual(owner.post(f"/questions/{qid}", data={"answer": "Yes, Monday 9 works"}).status_code, 303)
            self.assertEqual(len(self.sent), 2)
            self.assertEqual(str(self.sent[1].url), "https://fcm.googleapis.com/fcm/send/desk-device")
            back = json.loads(decrypt(self.sent[1].content, desk_device, desk_auth))
            self.assertEqual(back["title"], "Jae answered: Yes, Monday 9 works")
            self.assertEqual(back["url"], f"/questions#mine-{qid}")

            self.assertEqual(desk.post(f"/questions/{qid}/clear").status_code, 303)  # reading it sends nothing
            self.assertEqual(len(self.sent), 2)

    def test_many_queue_items_at_once_make_one_alert(self):
        owner = self.login("owner")
        with mock.patch.dict(os.environ, vapid_env()):
            _, device, auth = self.subscribe(owner)
            with self.Session() as db:
                for n in range(6):
                    db.add(DispatchItem(quo_conversation_id=f"c{n}", customer_phone="+1602555010" + str(n),
                                        last_message_id="m", status="needs_owner"))
                db.commit()
        self.assertEqual([m["title"] for m in self.received(device, auth)], ["6 items need you"])

    # ── The dashboard's own key (no key settings on the service) ────────────

    NO_KEYS = {"VAPID_PUBLIC_KEY": "", "VAPID_PRIVATE_KEY": "", "VAPID_SUBJECT": ""}

    def test_owner_sets_up_alerts_with_a_key_nobody_sees(self):
        owner, desk = self.login("owner"), self.login("desk")
        with mock.patch.dict(os.environ, self.NO_KEYS):
            self.assertIn("The owner switches phone alerts on", desk.get("/settings").text)
            self.assertEqual(desk.post("/app/push/setup", headers=ORIGIN).status_code, 403)
            with self.Session() as db:
                self.assertEqual(db.query(PushKey).count(), 0)
            r = owner.post("/app/push/setup", headers=ORIGIN)
            self.assertEqual(r.status_code, 303)
            self.assertEqual(r.headers["location"], "/settings#phone-alerts")
            with self.Session() as db:
                private = db.get(PushKey, 1).private_key
            self.assertEqual(web_push.state(), "on")
            page = owner.get("/settings").text
            self.assertIn("data-push-on", page)
            self.assertNotIn("Set Up Phone Alerts", page)
            key = owner.get("/app/push/key").json()["key"]
            derived = ec.derive_private_key(int.from_bytes(unb64u(private), "big"), ec.SECP256R1())
            self.assertEqual(unb64u(key), web_push.public_bytes(derived))
            for text in (page, r.text, owner.get("/app/push/key").text):
                self.assertNotIn(private, text)  # the private half never leaves the server
            # Phones can sign up and get alerts signed with that key, from the shop's own address.
            response, device, auth = self.subscribe(owner)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(owner.post("/app/push/test", headers=ORIGIN).json()["sent"], 1)
            token, k = self.sent[-1].headers["authorization"][len("vapid t="):].split(", k=")
            self.assertEqual(k, key)
            head, claims, sig = token.split(".")
            self.assertEqual(json.loads(unb64u(claims))["sub"], "https://imperialautophx.com")
            raw = unb64u(sig)
            public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64u(key))
            public.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                          f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
            self.assertEqual(json.loads(decrypt(self.sent[-1].content, device, auth))["tag"], "test")
            # A second press keeps the first key, so phones that signed up keep working.
            owner.post("/app/push/setup", headers=ORIGIN)
            web_push.forget_stored_key()
            with self.Session() as db:
                self.assertEqual(db.query(PushKey).count(), 1)
                self.assertEqual(db.get(PushKey, 1).private_key, private)
            self.assertEqual(owner.get("/app/push/key").json()["key"], key)
            # Saves hear about it without a database read of their own.
            with self.Session() as db:
                db.add(Payment(invoice_id=1, amount=12, method="cash"))
                db.commit()
        self.assertEqual(len(self.sent), 2)

    def test_key_settings_win_over_the_dashboards_own_key(self):
        owner = self.login("owner")
        with mock.patch.dict(os.environ, self.NO_KEYS):
            owner.post("/app/push/setup", headers=ORIGIN)
            stored = owner.get("/app/push/key").json()["key"]
        with mock.patch.dict(os.environ, vapid_env()):
            self.assertEqual(owner.get("/app/push/key").json()["key"], os.environ["VAPID_PUBLIC_KEY"])
            self.assertNotEqual(os.environ["VAPID_PUBLIC_KEY"], stored)
            self.assertNotIn("Set Up Phone Alerts", owner.get("/settings").text)
        half = dict(self.NO_KEYS, VAPID_PUBLIC_KEY=web_push.new_key_pair()[0])
        with mock.patch.dict(os.environ, half):  # a half-set pair is off, never quietly the stored key
            self.assertFalse(web_push.enabled())

    def test_no_set_up_button_before_the_key_table_exists(self):
        PushKey.__table__.drop(self.engine)
        owner = self.login("owner")
        with mock.patch.dict(os.environ, self.NO_KEYS):
            self.assertEqual(web_push.state(), "off")
            page = owner.get("/settings").text
            self.assertIn("Phone alerts aren't switched on", page)
            self.assertNotIn("Set Up Phone Alerts", page)
            self.assertEqual(owner.post("/app/push/setup", headers=ORIGIN).status_code, 303)
            self.assertEqual(web_push.state(), "off")

    def test_hooks_do_nothing_with_push_off(self):
        with mock.patch.dict(os.environ, {"VAPID_PUBLIC_KEY": "", "VAPID_PRIVATE_KEY": "", "VAPID_SUBJECT": ""}):
            with mock.patch.object(web_push, "notify_owners") as notify:
                with self.Session() as db:
                    db.add(Payment(invoice_id=1, amount=5, method="cash"))
                    db.commit()
        notify.assert_not_called()

    def test_background_thread_sends_without_blocking_the_save(self):
        web_push._sync = False
        owner = self.login("owner")
        with mock.patch.dict(os.environ, vapid_env()):
            self.subscribe(owner)
            with self.Session() as db:
                db.add(Payment(invoice_id=1, amount=42, method="cash"))
                db.commit()
            web_push._queue.join()
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
