"""The open app's live pulse: one cheap signature of what the owner cares about.

/app/pulse (app/routes/app_live.py) reads it every few seconds and tells the page only when it changes,
so the bell and the Needs-you list refresh at once instead of waiting for the next poll.

One statement per tick, made of max()/id lookups, and shared by every open page: the shop-wide part is
cached for SHARED_SECONDS, so ten open tabs still cost one round trip. The bell number is each person's own
(notifications.bell_count, cached a minute); when the shop-wide part changes, the bell is re-counted at once.
"""
import hashlib
import threading
import time
from types import SimpleNamespace

from sqlalchemy import inspect, text

SHARED_SECONDS = 4.0
TABLE_RECHECK = 600.0

# (table, expression). Each one is a scalar subquery; tables a database doesn't have are left out.
PARTS = (
    ("communications", "(SELECT max(id) FROM communications WHERE direction = 'inbound')"),  # newest customer message
    ("dispatch_items", "(SELECT max(id) FROM dispatch_items)"),  # newest queue item (texts, web bookings)
    ("dispatch_items", "(SELECT max(updated_at) FROM dispatch_items)"),  # any queue item changed
    ("payments", "(SELECT max(id) FROM payments)"),  # newest payment
    ("job_deposits", "(SELECT max(id) FROM job_deposits)"),  # newest deposit
    ("line_items", "(SELECT max(decided_at) FROM line_items)"),  # newest line yes/no
    ("appointments", "(SELECT max(id) FROM appointments)"),  # newest appointment, web bookings included
)

session_factory = None  # tests point this at their own database
_lock = threading.Lock()
_shared = {"at": -1e9, "sig": "", "tables_at": -1e9, "tables": None}


def _factory():
    if session_factory is not None:
        return session_factory
    from app.database import SessionLocal
    return SessionLocal


def _statement(db) -> str | None:
    now = time.monotonic()
    if _shared["tables"] is None or now - _shared["tables_at"] > TABLE_RECHECK:
        _shared["tables"] = set(inspect(db.get_bind()).get_table_names())
        _shared["tables_at"] = now
    exprs = [expr for table, expr in PARTS if table in _shared["tables"]]
    return ("SELECT " + ", ".join(exprs)) if exprs else None


def shop_signature() -> str:
    """Short hash of the shop-wide part. Fresh session, closed before returning. Never raises."""
    with _lock:
        now = time.monotonic()
        if now - _shared["at"] < SHARED_SECONDS:
            return _shared["sig"]
        values: tuple = ()
        try:
            with _factory()() as db:
                sql = _statement(db)
                if sql:
                    values = tuple(db.execute(text(sql)).one())
                db.rollback()
        except Exception:  # noqa: BLE001 - a failed read keeps the last signature; the page just doesn't update
            _shared["tables"] = None
            return _shared["sig"]
        sig = hashlib.sha1(repr(values).encode()).hexdigest()[:12]
        _shared.update(at=now, sig=sig)
        return sig


def snapshot(user_id: int, role: str, last_shop: str | None = None) -> dict:
    """{"bell": n, "sig": "..."} for one person. Runs in a worker thread, never on the event loop."""
    from app import notifications
    shop = shop_signature()
    who = SimpleNamespace(id=user_id, role=role)
    if last_shop is not None and shop != last_shop:
        notifications._count_cache.pop(user_id, None)  # something changed: count the bell now, not in a minute
    bell = notifications.bell_count(who)
    return {"bell": bell, "sig": f"{shop}.{bell}", "shop": shop}


def reset() -> None:
    """Forget the cached signature and table list (tests, or after a migration)."""
    with _lock:
        _shared.update(at=-1e9, sig="", tables_at=-1e9, tables=None)
