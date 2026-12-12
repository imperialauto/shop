"""Phone alerts through Web Push, so the owner hears about the shop in the app instead of by text or call.

Standards, implemented with `cryptography` only:
- RFC 8291 message encryption (aes128gcm content coding, one record, no padding).
- RFC 8292 VAPID: an ES256 JWT for the push service's origin, sent as `Authorization: vapid t=..., k=...`.

Switched on by a signing key, from one of two places:
- the service settings VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY (base64url raw P-256 keys, from
  scripts/make_vapid_keys.py) plus VAPID_SUBJECT (mailto: or https:); or
- with neither key setting present, a key the dashboard made for itself on the server (push_keys table,
  the owner's Set Up button on Settings). Nobody sees or copies that private key; the subject is the shop's
  own address (VAPID_SUBJECT if set, else public_links.base_url()).
With no key, a half-set or mismatched pair, push is off everywhere: nothing is collected, nothing is sent,
and Settings says so.

What gets sent (to every active owner login's devices), all from one place, the session hooks below:
- a queue item lands in Needs you (new, moved to needs_owner, or a newer customer message on one),
- the customer answers estimate lines (website_alerts.queue_decision's item),
- a payment or deposit is recorded,
- a web booking arrives (website_alerts.queue's booking item),
- a staff login (like Julie) asks the owner a question (app/owner_questions.py staff_ask),
- Claude asks the owner a question (owner_questions.ask),
- a new U-Haul roadside offer or repair request lands on the U-Haul page (app/uhaul.py receive),
- Railway says the app crashed or a deploy failed (app/deploy_alerts.py opens or reopens its task).
Each result is logged on uvicorn's logger (web_push_result), so the Railway logs show what Apple or
Google answered; Settings lists each of the person's devices and whether its last alerts went through.
And alerts that go to someone else: when the owner answers a staff question, the asker's own devices
get it, not the owner's; and office logins' devices also get customer texts, missed calls and new web
bookings (STAFF_KINDS), the intake and reply work the office coordinator does.
Alerts carry a name and a short summary; phone numbers and email addresses are scrubbed out.
Sending happens in one background thread after the change commits; it never raises into the caller.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import struct
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from app.push_model import KEYS_TABLE, TABLE, PushKey, PushSubscription

log = logging.getLogger(__name__)
_out = logging.getLogger("uvicorn.error")

TIMEOUT = 5.0
RECORD_SIZE = 4096
MAX_PAYLOAD = 3000  # bytes of JSON; well under one 4096-byte record
DEFAULT_TTL = 24 * 3600  # a phone that's off for a day still gets it
JWT_HOURS = 12  # RFC 8292: at most 24
MAX_DEVICES_PER_USER = 10
DISABLE_AFTER_FAILURES = 10
MAX_QUEUE_ALERTS = 3  # more Needs-you items than this in one change become one summary alert
MAX_ALERTS_PER_CHANGE = 6
# Push services the browsers use. Anything else is refused, so a subscription can't point the server elsewhere.
PUSH_HOSTS = ("fcm.googleapis.com", "android.googleapis.com", "push.services.mozilla.com",
              "updates.push.services.mozilla.com", "web.push.apple.com", "push.apple.com", "notify.windows.com")

_transport = None  # tests put an httpx.MockTransport here; never the network in tests
session_factory = None  # tests point this at their own database; default is app.database.SessionLocal
_sync = False  # tests: send inline instead of on the background thread


# ── Keys and settings ──────────────────────────────────────────────────────

def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64u(text: str) -> bytes:
    text = (text or "").strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def public_bytes(key) -> bytes:
    public = key.public_key() if hasattr(key, "public_key") else key
    return public.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def new_key_pair() -> tuple[str, str]:
    """(public, private) as base64url raw keys, the form VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY take."""
    key = ec.generate_private_key(ec.SECP256R1())
    return b64u(public_bytes(key)), b64u(key.private_numbers().private_value.to_bytes(32, "big"))


class Config:
    def __init__(self, private_key, public_b64: str, subject: str):
        self.private_key = private_key
        self.public_b64 = public_b64
        self.subject = subject


_config_cache: dict = {}


def config(lookup: bool = True) -> Config | None:
    """The VAPID settings, or None when push is off (unset or not a matching key pair).

    With no key settings on the service, the server-made key is used (see stored_config). lookup=False
    never touches the database: it answers from what's already loaded (the save hooks use that).
    """
    raw = (os.getenv("VAPID_PUBLIC_KEY", "").strip(), os.getenv("VAPID_PRIVATE_KEY", "").strip(),
           os.getenv("VAPID_SUBJECT", "").strip())
    if not raw[0] and not raw[1]:
        return stored_config(lookup)
    if raw in _config_cache:
        return _config_cache[raw]
    found = None
    if all(raw):
        try:
            private_raw = unb64u(raw[1])
            if len(private_raw) != 32:
                raise ValueError("private key must be 32 bytes")
            key = ec.derive_private_key(int.from_bytes(private_raw, "big"), ec.SECP256R1())
            public = b64u(public_bytes(key))
            if public != b64u(unb64u(raw[0])):
                raise ValueError("public key does not match the private key")
            if not raw[2].startswith(("mailto:", "https://")):
                raise ValueError("VAPID_SUBJECT must start with mailto: or https://")
            found = Config(key, public, raw[2])
        except Exception as exc:  # noqa: BLE001 - a bad setting turns push off, never breaks a page
            log.warning("web_push_config_invalid reason=%s", str(exc)[:80])
    _config_cache.clear()
    _config_cache[raw] = found
    return found


# ── The server-made key ────────────────────────────────────────────────────

_stored: dict = {"cfg": None, "checked": None, "table": False}  # loaded key, when last looked, table seen
_stored_lock = threading.Lock()
STORED_RECHECK = 60  # seconds between looks while there's no key yet


def _subject() -> str:
    subject = os.getenv("VAPID_SUBJECT", "").strip()
    if subject.startswith(("mailto:", "https://")):
        return subject
    from app.public_links import base_url
    return base_url()


def _config_from_private(private_b64: str) -> Config | None:
    try:
        private_raw = unb64u(private_b64)
        if len(private_raw) != 32:
            raise ValueError("stored key must be 32 bytes")
        key = ec.derive_private_key(int.from_bytes(private_raw, "big"), ec.SECP256R1())
        return Config(key, b64u(public_bytes(key)), _subject())
    except Exception as exc:  # noqa: BLE001
        log.warning("web_push_stored_key_invalid reason=%s", str(exc)[:80])
        return None


def stored_config(lookup: bool = True) -> Config | None:
    """The key the dashboard made for itself, once loaded. Looks in the database at most once a minute
    until one exists, then keeps it for the life of the process."""
    if _stored["cfg"] is not None or not lookup:
        return _stored["cfg"]
    now = time.monotonic()
    if _stored["checked"] is not None and now - _stored["checked"] < STORED_RECHECK:
        return None
    with _stored_lock:
        if _stored["cfg"] is not None:
            return _stored["cfg"]
        _stored["checked"] = now
        try:
            with _factory()() as db:
                _stored["table"] = inspect(db.get_bind()).has_table(KEYS_TABLE)
                row = db.get(PushKey, 1) if _stored["table"] else None
                if row is not None:
                    _stored["cfg"] = _config_from_private(row.private_key)
        except Exception:  # noqa: BLE001 - no key, push stays off; never breaks a page
            log.warning("web_push_stored_key_read_failed")
    return _stored["cfg"]


def env_keys_set() -> bool:
    return bool(os.getenv("VAPID_PUBLIC_KEY", "").strip() or os.getenv("VAPID_PRIVATE_KEY", "").strip())


def can_make_key() -> bool:
    """True when the owner's Set Up button can switch alerts on: no key settings, no key yet, both tables there."""
    if env_keys_set() or stored_config() is not None:
        return False
    return bool(_stored["table"]) and table_ready()


def make_server_key(db: Session) -> bool:
    """Makes and keeps the dashboard's own signing key (once; a second call keeps the first key).
    The private key is never returned, logged or shown. Commits. True when a key is in place afterwards."""
    if env_keys_set():
        return False
    if db.get(PushKey, 1) is None:
        key = ec.generate_private_key(ec.SECP256R1())
        db.add(PushKey(id=1, private_key=b64u(key.private_numbers().private_value.to_bytes(32, "big"))))
        try:
            db.commit()
            log.info("web_push_server_key_made")
        except Exception:  # noqa: BLE001 - another request made it first; keep theirs
            db.rollback()
    forget_stored_key()
    return stored_config() is not None


def forget_stored_key() -> None:
    """Drop what's loaded so the next look reads the database again (tests, and right after Set Up)."""
    _stored.update(cfg=None, checked=None, table=False)


def enabled(lookup: bool = True) -> bool:
    return config(lookup) is not None


_table_ok: list = [None, False]  # [when last checked (None: never), found]


def table_ready() -> bool:
    """True once the push_subscriptions table exists (migration applied). Checked at most once a minute."""
    now = time.monotonic()
    if _table_ok[1] or (_table_ok[0] is not None and now - _table_ok[0] < 60):
        return _table_ok[1]
    _table_ok[0] = now
    try:
        factory = _factory()
        with factory() as db:
            _table_ok[1] = inspect(db.get_bind()).has_table(TABLE)
    except Exception:  # noqa: BLE001
        _table_ok[1] = False
    return _table_ok[1]


def state() -> str:
    """off (no keys), setup (no keys, but the owner's Set Up button can make one), no_table (keys set,
    migration not applied) or on."""
    if not enabled():
        return "setup" if can_make_key() else "off"
    return "on" if table_ready() else "no_table"


# ── RFC 8291 encryption and RFC 8292 VAPID ─────────────────────────────────

def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def _expand(prk: bytes, info: bytes, length: int) -> bytes:
    return _hmac(prk, info + b"\x01")[:length]  # HKDF-Expand, one block is enough for <= 32 bytes


def encrypt(payload: bytes, p256dh: str, auth: str, salt: bytes | None = None, sender_key=None) -> bytes:
    """The aes128gcm body for one device: header (salt, record size, sender key) then one record."""
    ua_public = unb64u(p256dh)
    auth_secret = unb64u(auth)
    if len(ua_public) != 65 or ua_public[0] != 4:
        raise ValueError("p256dh must be an uncompressed P-256 point")
    if len(auth_secret) != 16:
        raise ValueError("auth must be 16 bytes")
    receiver = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    sender = sender_key or ec.generate_private_key(ec.SECP256R1())
    as_public = public_bytes(sender)
    shared = sender.exchange(ec.ECDH(), receiver)
    ikm = _expand(_hmac(auth_secret, shared), b"WebPush: info\x00" + ua_public + as_public, 32)
    salt = salt or os.urandom(16)
    prk = _hmac(salt, ikm)
    cek = _expand(prk, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _expand(prk, b"Content-Encoding: nonce\x00", 12)
    record = payload + b"\x02"  # last-record delimiter, no padding
    if len(record) + 16 > RECORD_SIZE:
        raise ValueError("payload too large for one record")
    header = salt + struct.pack("!I", RECORD_SIZE) + bytes([len(as_public)]) + as_public
    return header + AESGCM(cek).encrypt(nonce, record, None)


def audience(endpoint: str) -> str:
    parts = urlsplit(endpoint)
    return f"{parts.scheme}://{parts.netloc}"


def vapid_jwt(endpoint: str, cfg: Config, now: float | None = None) -> str:
    header = {"typ": "JWT", "alg": "ES256"}
    claims = {"aud": audience(endpoint), "exp": int(now if now is not None else time.time()) + JWT_HOURS * 3600,
              "sub": cfg.subject}
    signing_input = (b64u(json.dumps(header, separators=(",", ":")).encode()) + "."
                     + b64u(json.dumps(claims, separators=(",", ":")).encode()))
    r, s = decode_dss_signature(cfg.private_key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256())))
    return signing_input + "." + b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def vapid_header(endpoint: str, cfg: Config, now: float | None = None) -> str:
    return f"vapid t={vapid_jwt(endpoint, cfg, now)}, k={cfg.public_b64}"


def endpoint_ok(endpoint) -> bool:
    """https on a known push service, no port, no user info."""
    if not isinstance(endpoint, str) or len(endpoint) > 1000 or any(c.isspace() for c in endpoint):
        return False
    try:
        parts = urlsplit(endpoint)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username or parts.password or port not in (None, 443):
        return False
    return any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)


def keys_ok(p256dh, auth) -> bool:
    try:
        point, secret = unb64u(p256dh), unb64u(auth)
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
        return len(point) == 65 and len(secret) == 16
    except Exception:  # noqa: BLE001
        return False


# ── Payloads ───────────────────────────────────────────────────────────────

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<![\w$])\+?1?[\s.-]?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)")
_TOPIC = re.compile(r"[^A-Za-z0-9_-]")


def scrub(text, limit: int) -> str:
    text = _PHONE.sub("[number]", _EMAIL.sub("[email]", str(text or "")))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def payload(title: str, body: str, url: str = "/dashboard", tag: str = "") -> dict:
    """Exactly what the service worker receives: {"title", "body", "url", "tag"}."""
    if not isinstance(url, str) or not url.startswith("/") or url.startswith("//"):
        url = "/dashboard"
    return {"title": scrub(title, 80) or "Imperial Auto Care", "body": scrub(body, 180), "url": url[:300],
            "tag": _TOPIC.sub("-", tag or "")[:64]}


# ── Sending ────────────────────────────────────────────────────────────────

def send_one(sub, data: dict, cfg: Config, ttl: int = DEFAULT_TTL, urgency: str = "normal") -> int | None:
    """POSTs one encrypted message. Returns the push service's status code, or None when it couldn't be reached."""
    if not endpoint_ok(sub.endpoint):
        return 404  # treated as gone
    raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_PAYLOAD:
        data = dict(data, body=data.get("body", "")[:100])
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    body = encrypt(raw, sub.p256dh, sub.auth)
    headers = {"Authorization": vapid_header(sub.endpoint, cfg), "TTL": str(int(ttl)),
               "Urgency": urgency if urgency in ("very-low", "low", "normal", "high") else "normal",
               "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream"}
    topic = _TOPIC.sub("", data.get("tag") or "")[:32]
    if topic:
        headers["Topic"] = topic  # a newer alert with the same tag replaces one still waiting on the phone
    try:
        with httpx.Client(timeout=TIMEOUT, transport=_transport, follow_redirects=False) as client:
            return client.post(sub.endpoint, content=body, headers=headers).status_code
    except httpx.HTTPError:
        return None


def deliver(db: Session, subs: list, data: dict, urgency: str = "normal") -> dict:
    """Sends one alert to each device and records how each went. Caller commits."""
    cfg = config()
    counts = {"sent": 0, "gone": 0, "failed": 0}
    if cfg is None:
        return counts
    now = datetime.now(timezone.utc)
    for sub in subs:
        try:
            status = send_one(sub, data, cfg, urgency=urgency)
        except Exception:  # noqa: BLE001 - one bad device never stops the rest
            log.exception("web_push_send_error sub=%s", sub.id)
            status = None
        if status is not None and 200 <= status < 300:
            sub.last_ok_at, sub.failed_count = now, 0
            counts["sent"] += 1
        elif status in (404, 410):
            sub.disabled_at = now  # the browser unsubscribed or the app was removed
            counts["gone"] += 1
        else:
            sub.failed_count = (sub.failed_count or 0) + 1
            if sub.failed_count >= DISABLE_AFTER_FAILURES:
                sub.disabled_at = now
            counts["failed"] += 1
        # uvicorn's own logger, so each result shows in the Railway logs (this module's INFO lines don't)
        (_out.info if status is not None and 200 <= status < 300 else _out.warning)(
            "web_push_result sub=%s service=%s status=%s", sub.id, service_name(sub.endpoint), status)
    return counts


_PHOENIX = ZoneInfo("America/Phoenix")
_SERVICES = (("web.push.apple.com", "iPhone or iPad"), ("fcm.googleapis.com", "Chrome"),
             ("updates.push.services.mozilla.com", "Firefox"), ("notify.windows.com", "Edge"))


def service_name(endpoint: str) -> str:
    host = (urlsplit(endpoint or "").hostname or "").lower()
    for suffix, name in _SERVICES:
        if host == suffix or host.endswith("." + suffix):
            return name
    return "Browser"


def devices(db: Session, user_id: int) -> list[dict]:
    """This person's devices with how their last alerts went, newest first, for Settings."""
    rows = (db.query(PushSubscription).filter(PushSubscription.user_id == user_id)
            .order_by(PushSubscription.created_at.desc(), PushSubscription.id.desc()).limit(MAX_DEVICES_PER_USER).all())
    out = []
    for sub in rows:
        if sub.disabled_at is not None:
            state = "Off: this device stopped taking alerts. Turn alerts on again from it."
        elif (sub.failed_count or 0) > 0:
            state = f"Last {sub.failed_count} alert{'s' if sub.failed_count != 1 else ''} didn't go through"
        elif sub.last_ok_at is not None:
            state = "Working"
        else:
            state = "No alert sent yet"
        last = sub.last_ok_at
        if last is not None:
            last = (last if last.tzinfo else last.replace(tzinfo=timezone.utc)).astimezone(_PHOENIX)
        out.append({"id": sub.id, "name": service_name(sub.endpoint), "added": sub.created_at,
                    "last_ok": last.strftime("%b %-d, %-I:%M %p") if last else "", "state": state, "ok": sub.disabled_at is None and not sub.failed_count})
    return out


def active_subs(db: Session, user_id: int | None = None) -> list:
    from app.models import User
    q = db.query(PushSubscription).join(User, User.id == PushSubscription.user_id).filter(
        PushSubscription.disabled_at.is_(None), User.is_active.isnot(False))
    if user_id is not None:
        q = q.filter(PushSubscription.user_id == user_id)
    else:
        q = q.filter(User.role == "owner")
    return q.order_by(PushSubscription.id).all()


# What an office coordinator's phone gets besides answers to her own questions: customers texting or
# calling the shop line, and new web bookings. That's her intake and reply work. Money, email, U-Haul,
# app problems and questions for the owner stay on the owner's devices only.
STAFF_KINDS = ("text", "booking")
STAFF_ROLES = ("office",)


def staff_subs(db: Session) -> list:
    """Working devices of active office logins."""
    from app.models import User
    return (db.query(PushSubscription).join(User, User.id == PushSubscription.user_id)
            .filter(PushSubscription.disabled_at.is_(None), User.is_active.isnot(False), User.role.in_(STAFF_ROLES))
            .order_by(PushSubscription.id).all())


def _factory():
    if session_factory is not None:
        return session_factory
    from app.database import SessionLocal
    return SessionLocal


# ── Background thread ──────────────────────────────────────────────────────

_queue: "queue.Queue[list]" = queue.Queue(maxsize=200)
_worker: list = []
_worker_lock = threading.Lock()


def notify_owners(events: list[dict]) -> None:
    """Hands events to the sender thread. Never raises, never blocks."""
    try:
        if not events or not enabled(lookup=False):
            return
        if _sync:
            _run(events)
            return
        _queue.put_nowait(events)
        with _worker_lock:
            if not _worker or not _worker[0].is_alive():
                thread = threading.Thread(target=_loop, name="web-push", daemon=True)
                _worker[:] = [thread]
                thread.start()
    except queue.Full:
        log.warning("web_push_queue_full dropped=%s", len(events))
    except Exception:  # noqa: BLE001
        log.exception("web_push_notify_failed")


def _loop() -> None:
    while True:
        events = _queue.get()
        try:
            _run(events)
        except Exception:  # noqa: BLE001
            log.exception("web_push_batch_failed")
        finally:
            _queue.task_done()


def _run(events: list[dict]) -> None:
    if not table_ready():
        return
    with _factory()() as db:
        try:
            for e in events:
                if e["kind"] == "answer":  # to the person who asked, never the owner's devices
                    asker = active_subs(db, e["user_id"]) if e.get("user_id") else []
                    if asker:
                        deliver(db, asker, answer_alert(db, e), "normal")
                elif e["kind"] == "fixed":  # to the person who reported it, never everyone's devices
                    uid = fixed_recipient(db, e)
                    reporter = active_subs(db, uid) if uid else []
                    if reporter:
                        deliver(db, reporter, fixed_alert(e), "normal")
            alerts = build_alerts(db, [e for e in events if e["kind"] not in ("answer", "fixed")])
            subs = active_subs(db) if alerts else []
            for data, urgency in alerts if subs else []:
                deliver(db, subs, data, urgency)
            staff_events = [e for e in events if e["kind"] in STAFF_KINDS]
            staff = staff_subs(db) if staff_events else []
            for data, urgency in build_alerts(db, staff_events) if staff else []:
                deliver(db, staff, data, urgency)
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            log.exception("web_push_run_failed")


def _name(db: Session, customer_id) -> str:
    if not customer_id:
        return ""
    from app.models import Customer
    c = db.get(Customer, customer_id)
    if c is None:
        return ""
    if getattr(c, "customer_type", None) in ("fleet",) and c.fleet_name:
        return c.fleet_name
    return " ".join(p for p in (c.first_name, c.last_name) if p)


def _web_order(key: str) -> str:
    """The job number in a website item's key (WEB123, WEB123-decision), or ""."""
    m = re.fullmatch(r"WEB(\d+)(?:-decision)?", key or "")
    return m.group(1) if m else ""


def _owner_first(db: Session) -> str:
    from app.models import User
    from app.owner_questions import first_name
    owner = db.query(User).filter(User.role == "owner", User.is_active.isnot(False)).order_by(User.id).first()
    return (first_name(owner) if owner else "") or "The owner"


def answer_alert(db: Session, e: dict) -> dict:
    """What the asker's phone shows when the owner answers: his answer up top, their question under it."""
    return payload(f"{_owner_first(db)} answered: {e.get('answer', '')}", e.get("question", ""),
                   f"/questions#mine-{e['id']}", f"answer-{e['id']}")


def build_alerts(db: Session, events: list[dict]) -> list[tuple[dict, str]]:
    """[(payload, urgency)] for one committed change. Many Needs-you items at once become one alert."""
    alerts: list[tuple[dict, str]] = []
    texts = {e["id"]: e for e in events if e["kind"] == "text"}  # a text's own alert covers its Needs-you item
    queue_items = list(texts.values()) + [e for e in events if e["kind"] == "queue" and e["id"] not in texts]
    if any(e["kind"] == "uhaul" for e in events):  # the U-Haul alert already covers its email's Needs-you item
        queue_items = [e for e in queue_items if not e.get("uhaul_mail")]
    for e in events:
        kind = e["kind"]
        if kind == "email":
            head = f"Email from {e.get('name') or 'someone'}"
            alerts.append((payload(head, e.get("summary", ""), f"/mail/t/{e['thread_id']}" if e.get("thread_id")
                                   else "/mail", f"mail-{e.get('thread_id') or e['id']}"), "normal"))
        elif kind == "problem":
            alerts.append((payload(e.get("title") or "The dashboard needs a look", e.get("detail", ""),
                                   "/dashboard", f"problem-{e['id']}"), "high"))
        elif kind == "uhaul":
            if e.get("roadside"):
                head = "U-Haul roadside offer" + (f": {e['name']}" if e.get("name") else "")
            else:
                head = "U-Haul repair request" + (f": RPO {e['rpo']}" if e.get("rpo") else "")
            alerts.append((payload(head, e.get("summary", ""), f"/uhaul/{e['id']}", f"uhaul-{e['id']}"), "high"))
        elif kind == "owner_question":
            head = "Question for you" + (f": {e['about']}" if e.get("about") else "")
            alerts.append((payload(head, e.get("question", ""), f"/questions#question-{e['id']}",
                                   f"question-{e['id']}"), "normal"))
        elif kind == "question":
            head = f"{e.get('name') or 'Staff'} asked" + (f": {e['about']}" if e.get("about") else "")
            if e.get("urgent"):
                head += ", customer waiting"
            alerts.append((payload(head, e.get("question", ""), f"/questions#question-{e['id']}", f"question-{e['id']}"),
                           "high" if e.get("urgent") else "normal"))
        elif kind == "booking":
            order = _web_order(e["key"])
            who = _name(db, e.get("customer_id")) or "a customer"
            alerts.append((payload(f"New web booking: {who}", e.get("summary", ""),
                                   f"/ro/{order}" if order else "/dashboard/inbox", f"web-{order or e['id']}"), "high"))
        elif kind == "payment":
            from app.models import Invoice
            inv = db.get(Invoice, e["invoice_id"])
            ro = inv.repair_order if inv is not None else None
            who = _name(db, ro.customer_id) if ro is not None else ""
            bits = [who, f"Job #{ro.id}" if ro is not None else "", (e.get("method") or "").replace("_", " ")]
            alerts.append((payload(f"Payment recorded: ${e['amount']:,.2f}", " · ".join(b for b in bits if b),
                                   f"/invoices/{e['invoice_id']}", f"pay-{e['id']}"), "normal"))
        elif kind == "deposit":
            from app.models import RepairOrder
            ro = db.get(RepairOrder, e["ro_id"])
            who = _name(db, ro.customer_id) if ro is not None else ""
            bits = [who, f"Job #{e['ro_id']}", (e.get("method") or "").replace("_", " ")]
            alerts.append((payload(f"Deposit recorded: ${e['amount']:,.2f}", " · ".join(b for b in bits if b),
                                   f"/ro/{e['ro_id']}", f"deposit-{e['id']}"), "normal"))
    if len(queue_items) > MAX_QUEUE_ALERTS:
        alerts.append((payload(f"{len(queue_items)} items need you", "Open Needs you to see them.",
                               "/dashboard/inbox", "queue-batch"), "normal"))
    else:
        for e in queue_items:
            key = e.get("key") or ""
            order = _web_order(key)
            who = _name(db, e.get("customer_id")) or e.get("name") or ""
            if e["kind"] == "text":  # a customer's text or missed call: opens that customer's reply sheet
                car = e.get("vehicle") or ""
                lead = "Missed call" if e.get("missed") or e.get("missed_call") else "Text"
                title = f"{lead} from {who or 'a new number'}" + (f" · {car}" if car else "")
                url, tag = f"/dashboard/inbox?reply={e['id']}", f"queue-{e['id']}"
            elif key.endswith("-decision") and order:
                title, url, tag = f"{who or 'Customer'} answered the estimate", f"/ro/{order}", f"approval-{order}"
            elif order and e.get("category") == "estimate":
                title, url, tag = f"New web request: {who or 'a customer'}", f"/ro/{order}", f"web-{order}"
            elif key.startswith("WEB"):  # website requests and emails: called or answered from their own screens
                title, url, tag = f"Needs you: {who}" if who else "Needs you", "/dashboard/inbox", f"queue-{e['id']}"
            else:  # a customer text or call on the shop line: opens that customer's reply sheet
                car = e.get("vehicle") or ""
                lead = "Missed call" if e.get("missed_call") else "Text"
                title = f"{lead} from {who or 'a new number'}" + (f" · {car}" if car else "")
                url, tag = f"/dashboard/inbox?reply={e['id']}", f"queue-{e['id']}"
            alerts.append((payload(title, e.get("summary", ""), url, tag), "high" if e.get("urgent") else "normal"))
    return alerts[:MAX_ALERTS_PER_CHANGE]


def send_test(db: Session, user_id: int) -> dict:
    """Sends a test alert to this person's own devices, right now. Caller commits."""
    subs = active_subs(db, user_id)
    counts = deliver(db, subs, payload("Phone alerts are on", "This is a test from the Imperial dashboard.",
                                       "/settings#phone-alerts", "test"), "normal")
    counts["devices"] = len(subs)
    return counts


# ── Hooks: one place that sees every change ────────────────────────────────

_PENDING = "web_push_events"


def add_event(session, event_data: dict) -> None:
    """Queues one alert to go out when this save commits (a customer text, an email). Never raises."""
    try:
        if enabled(lookup=False):
            session.info.setdefault(_PENDING, []).append(event_data)
    except Exception:  # noqa: BLE001
        log.exception("web_push_add_event_failed")


def text_event(item, missed_call: bool = False) -> dict:
    """A customer's text (or missed call) just landed on this queue item."""
    data = _item_event(item, "text")
    data.update(status=item.status or "", missed=bool(missed_call))
    return data


def _item_event(obj, kind: str) -> dict:
    return {"kind": kind, "id": obj.id, "category": obj.category, "key": obj.quo_conversation_id or "",
            "summary": obj.summary or "", "name": obj.contact_name or "", "customer_id": obj.customer_id,
            "urgent": (obj.urgency or "normal") != "normal", "vehicle": (obj.vehicle_text or "").strip()[:40],
            "missed_call": "missed_call" in (obj.approval_reasons or ""),
            "uhaul_mail": "U-Haul page (request #" in (obj.proposed_action or "")}


def _question_events(session) -> list[dict]:
    """A staff question just asked (to the owner), or the owner's answer to one (to the asker)."""
    from app.imperial_task_model import QUESTION_CATEGORY, ImperialTask
    from app.owner_questions import ANSWERED, SOURCE, STAFF_SOURCE, URGENT, WAITING, info
    found = []
    for obj in session.new:
        if isinstance(obj, ImperialTask) and obj.id is not None and obj.category == QUESTION_CATEGORY \
                and obj.source == SOURCE and obj.status == WAITING:  # Claude asking the owner
            data = info(obj)
            found.append({"kind": "owner_question", "id": obj.id, "about": data.get("about") or "",
                          "question": data.get("question") or obj.title})
        elif isinstance(obj, ImperialTask) and obj.id is not None and obj.category == QUESTION_CATEGORY \
                and obj.source == STAFF_SOURCE and obj.status == WAITING:
            data = info(obj)
            found.append({"kind": "question", "id": obj.id, "name": data.get("asker_name") or "Staff",
                          "about": data.get("about") or "", "question": data.get("question") or obj.title,
                          "urgent": obj.priority == URGENT})
    for obj in session.dirty:
        if not isinstance(obj, ImperialTask) or obj.id is None or obj.category != QUESTION_CATEGORY \
                or obj.source != STAFF_SOURCE or obj.status != ANSWERED:
            continue
        attrs = inspect(obj).attrs
        if attrs.status.history.has_changes() or attrs.details.history.has_changes():  # answered, or answer changed
            data = info(obj)
            found.append({"kind": "answer", "id": obj.id, "user_id": data.get("asker_id"),
                          "answer": data.get("answer") or "", "question": data.get("question") or obj.title})
    return found


def _problem_events(session) -> list[dict]:
    """The app crashed or a deploy failed (Railway's webhook opened, or reopened, the owner's fix-it task)."""
    from app.deploy_alerts import TASK_SOURCE
    from app.imperial_task_model import ImperialTask
    found = []
    for obj in list(session.new) + list(session.dirty):
        if not isinstance(obj, ImperialTask) or obj.id is None or obj.source != TASK_SOURCE or obj.status != "open":
            continue
        if obj not in session.new:
            status = inspect(obj).attrs.status.history
            if not status.has_changes() or (status.deleted and status.deleted[0] == "open"):
                continue  # already open: the owner heard about it the first time
        found.append({"kind": "problem", "id": obj.id, "title": obj.title or "", "detail": obj.details or ""})
    return found


def _fixed_events(session) -> list[dict]:
    """A Fix list report just marked fixed: its reporter hears about it on their own phone."""
    from app.imperial_task_model import ImperialTask, ImperialTaskAudit
    from app.routes.imperial_tasks import PROBLEM_CATEGORY
    found = []
    for obj in session.dirty:
        if not isinstance(obj, ImperialTask) or obj.id is None or obj.category != PROBLEM_CATEGORY \
                or obj.status != "done_verified":
            continue
        status = inspect(obj).attrs.status.history
        if not status.has_changes() or (status.deleted and status.deleted[0] == "done_verified"):
            continue
        by = next((a.actor for a in session.new if isinstance(a, ImperialTaskAudit) and a.task_id == obj.id
                   and a.action == "complete"), "")
        found.append({"kind": "fixed", "id": obj.id, "title": obj.title or "", "by": by or ""})
    return found


def fixed_recipient(db: Session, e: dict) -> int | None:
    """Who reported this problem, unless they are the one who marked it fixed. None: tell nobody."""
    from app.imperial_task_model import ImperialTaskAudit
    from app.models import User
    row = db.query(ImperialTaskAudit).filter(ImperialTaskAudit.task_id == e["id"],
                                             ImperialTaskAudit.action == "reported").first()
    actor = (row.actor if row else "") or ""
    if actor.startswith("user:owner (text)"):
        owner = db.query(User).filter(User.role == "owner", User.is_active.isnot(False)).order_by(User.id).first()
        uid = owner.id if owner else None
    elif actor.startswith("user:") and actor[5:].isdigit():
        uid = int(actor[5:])
    else:
        return None  # a crash or deploy report the app opened itself
    if e.get("by") in (f"owner:{uid}", f"user:{uid}"):
        return None
    return uid


def fixed_alert(e: dict) -> dict:
    return payload("Fixed: " + (e.get("title") or "the problem you reported"),
                   "The problem you reported was marked fixed.", "/notifications", f"fixed-{e['id']}")


def _uhaul_events(session) -> list[dict]:
    """A new U-Haul roadside offer or repair request landed on the U-Haul page."""
    try:
        from app.uhaul import UhaulRequest
    except Exception:  # noqa: BLE001
        return []
    found = []
    for obj in session.new:
        if isinstance(obj, UhaulRequest) and obj.id is not None and obj.status == "new":
            where = " · ".join(b for b in (obj.year_make, obj.location) if b)
            found.append({"kind": "uhaul", "id": obj.id, "roadside": obj.kind == "roadside",
                          "name": obj.customer_name or "", "rpo": obj.rpo_number or "",
                          "summary": where or (obj.reason or obj.subject or "")})
    return found


def _collect(session, flush_context) -> None:
    if not enabled(lookup=False):  # never a database read inside someone else's save
        return
    try:
        from app.dispatch_model import DispatchItem
        from app.models import JobDeposit, Payment
        found = []
        for obj in session.new:
            if isinstance(obj, DispatchItem) and obj.id is not None:
                if obj.category == "booking" and _web_order(obj.quo_conversation_id or ""):
                    found.append(_item_event(obj, "booking"))
                elif obj.status == "needs_owner":
                    found.append(_item_event(obj, "queue"))
            elif isinstance(obj, Payment) and obj.id is not None:
                if not (obj.reference or "").startswith("Deposit #"):  # a deposit moved onto the invoice, already announced
                    found.append({"kind": "payment", "id": obj.id, "invoice_id": obj.invoice_id,
                                  "amount": float(obj.amount or 0), "method": obj.method or ""})
            elif isinstance(obj, JobDeposit) and obj.id is not None:
                found.append({"kind": "deposit", "id": obj.id, "ro_id": obj.repair_order_id,
                              "amount": float(obj.amount or 0), "method": obj.method or ""})
        found.extend(_question_events(session))
        found.extend(_problem_events(session))
        found.extend(_fixed_events(session))
        found.extend(_uhaul_events(session))
        for obj in session.dirty:
            if not isinstance(obj, DispatchItem) or obj.id is None or obj.status != "needs_owner":
                continue
            attrs = inspect(obj).attrs
            status = attrs.status.history
            became = status.has_changes() and not (status.deleted and status.deleted[0] == "needs_owner")
            if became or attrs.last_message_id.history.has_changes():
                found.append(_item_event(obj, "queue"))
        if found:
            session.info.setdefault(_PENDING, []).extend(found)
    except Exception:  # noqa: BLE001 - alerts must never break a save
        log.exception("web_push_collect_failed")


def _after_commit(session) -> None:
    events = session.info.pop(_PENDING, None)
    if events:
        seen, unique = set(), []
        for e in events:  # an item flushed twice in one transaction alerts once
            mark = (e["kind"], e["id"])
            if mark not in seen:
                seen.add(mark)
                unique.append(e)
        notify_owners(unique)


def _after_rollback(session, previous=None) -> None:
    session.info.pop(_PENDING, None)


def register_hooks() -> None:
    if not event.contains(Session, "after_flush", _collect):
        event.listen(Session, "after_flush", _collect)
        event.listen(Session, "after_commit", _after_commit)
        event.listen(Session, "after_soft_rollback", _after_rollback)


register_hooks()
