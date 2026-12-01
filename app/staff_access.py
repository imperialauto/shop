"""Automatic access removal for staff logins (Plaid security item: de-provisioning).

- Turning a login off signs that person out everywhere, clears their two-step login (authenticator
  app and passkeys) and stops any assistant keys they made. Turning it back on never revives an old
  session: they sign in fresh and set up two-step again.
- A staff login nobody has used for the set number of days (Security & Privacy, "Turn off unused
  staff logins after") turns itself off. The owner's login never does. Counting starts the first
  time this code sees a login, so nobody is switched off on the day it goes live.
- Every change is written to the access log the owner sees in Settings.

Production migration: migrations/20261201_staff_access.sql (apply before deploying). Until it is
applied, the extra checks quietly do nothing, so a missing table can never lock anyone out.
"""
import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import Base

log = logging.getLogger("uvicorn.error")

SEEN_EVERY = timedelta(hours=1)      # how often "last used" is saved for one person
SWEEP_EVERY_SECONDS = 60 * 60        # how often idle logins are looked for
_last_sweep = [0.0]
_warned = set()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class StaffAccess(Base):
    __tablename__ = "staff_access"
    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    last_seen_at = Column(DateTime(timezone=True))
    sessions_ended_at = Column(DateTime(timezone=True))


class StaffAccessLog(Base):
    __tablename__ = "staff_access_log"
    id = Column(Integer, primary_key=True)
    at = Column(DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    actor_user_id = Column(Integer, ForeignKey("users.id"))  # empty when it happened automatically
    action = Column(String(40), nullable=False)
    detail = Column(String(200))


ACTION_LABELS = {
    "created": "Login created",
    "turned_off": "Turned off by owner",
    "auto_off": "Turned off automatically",
    "turned_on": "Turned back on",
    "password_reset": "Password reset",
    "sessions_ended": "Signed out everywhere",
    "two_step_cleared": "Two-step login cleared",
    "keys_revoked": "Assistant keys stopped",
}


def _aware(moment) -> datetime | None:
    if not isinstance(moment, datetime):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _guarded(db: Session, work, fallback=None):
    """Runs work(db) in a savepoint. A missing table (migration not applied) returns the fallback
    instead of breaking sign-in or the page."""
    try:
        with db.begin_nested():
            return work(db)
    except SQLAlchemyError as exc:
        name = exc.__class__.__name__
        if name not in _warned:  # once per process, not on every page
            _warned.add(name)
            log.warning("staff_access skipped (apply migrations/20261201_staff_access.sql?): %s", name)
        return fallback


def idle_limit_days() -> int:
    try:
        from app import security_controls
        return int(security_controls.value("staff_idle_days"))
    except Exception:
        return 0


def _row(db: Session, user_id: int, now: datetime) -> StaffAccess:
    row = db.get(StaffAccess, user_id)
    if row is None:  # first time seen: the idle clock starts now
        row = StaffAccess(user_id=user_id, last_seen_at=now)
        db.add(row)
        db.flush()
        db.info["staff_access_new"] = True  # tells the page gate there is something to save
    return row


def log_event(db: Session, user_id: int, action: str, actor_id: int | None = None, detail: str = "") -> None:
    def work(session):
        session.add(StaffAccessLog(at=utc_now(), user_id=user_id, actor_user_id=actor_id, action=action,
                                   detail=(detail or None) and detail[:200]))
        session.flush()
    _guarded(db, work)
    log.info("staff_access user=%s action=%s by=%s", user_id, action, actor_id if actor_id else "auto")


def _real(user) -> bool:
    """A saved login (stand-ins in tests have no whole-number id)."""
    return isinstance(getattr(user, "id", None), int)


def record_seen(db: Session, user, now: datetime | None = None, force: bool = False) -> bool:
    """Saves when someone last used their login, at most once an hour. True when it wrote."""
    if not _real(user):
        return False
    moment = now or utc_now()

    def work(session):
        row = _row(session, user.id, moment)
        seen = _aware(row.last_seen_at)
        if force or seen is None or moment - seen >= SEEN_EVERY:
            row.last_seen_at = moment
            session.flush()
            return True
        return False
    wrote = bool(_guarded(db, work, False))
    return bool(db.info.pop("staff_access_new", False)) or wrote


def session_ended(request, db: Session, user) -> bool:
    """True when this browser signed in before the login was turned off (or signed out everywhere)."""
    if not _real(user):
        return False

    def work(session):
        row = session.get(StaffAccess, user.id)
        ended = _aware(row.sessions_ended_at) if row else None
        if ended is None:
            return False
        started = request.session.get("login_at")
        if not isinstance(started, (int, float)):
            return True
        return datetime.fromtimestamp(started, timezone.utc) <= ended
    return bool(_guarded(db, work, False))


def is_idle(db: Session, user, now: datetime | None = None) -> bool:
    """A staff login unused for longer than the set days. The owner's login never counts."""
    days = idle_limit_days()
    if days <= 0 or not _real(user) or user.role == "owner" or user.is_active is False:
        return False
    moment = now or utc_now()

    def work(session):
        seen = _aware(_row(session, user.id, moment).last_seen_at) or moment
        return moment - seen > timedelta(days=days)
    return bool(_guarded(db, work, False))


def _revoke_keys(db: Session, user_id: int, actor_id: int | None, moment: datetime) -> int:
    try:
        from app import agent_keys
    except Exception:
        return 0

    def work(session):
        keys = session.query(agent_keys.AgentKey).filter(agent_keys.AgentKey.created_by_user_id == user_id,
                                                         agent_keys.AgentKey.revoked_at.is_(None)).all()
        for key in keys:
            key.revoked_at, key.revoked_by_user_id = moment, actor_id
        session.flush()
        return len(keys)
    return _guarded(db, work, 0) or 0


def end_sessions(db: Session, user_id: int, moment: datetime | None = None) -> None:
    stamp = moment or utc_now()

    def work(session):
        _row(session, user_id, stamp).sessions_ended_at = stamp
        session.flush()
    _guarded(db, work)


def clear_two_step(db: Session, user_id: int) -> bool:
    """Removes the authenticator app and every passkey. True when there was something to remove."""
    from app import passkeys
    from app.security import UserMfa
    removed = False
    mfa = db.get(UserMfa, user_id)
    if mfa is not None:
        db.delete(mfa)
        removed = True
    for passkey in passkeys.user_passkeys(db, user_id):
        db.delete(passkey)
        removed = True
    db.flush()
    return removed


def switch_off(db: Session, user, actor_id: int | None = None, reason: str = "") -> None:
    """Turns a staff login off and removes everything that could still get in. Caller commits."""
    moment = utc_now()
    user.is_active = False
    db.flush()
    log_event(db, user.id, "turned_off" if actor_id else "auto_off", actor_id, reason)
    end_sessions(db, user.id, moment)
    log_event(db, user.id, "sessions_ended", actor_id)
    if clear_two_step(db, user.id):
        log_event(db, user.id, "two_step_cleared", actor_id)
    stopped = _revoke_keys(db, user.id, actor_id, moment)
    if stopped:
        log_event(db, user.id, "keys_revoked", actor_id, f"{stopped} key{'s' if stopped != 1 else ''}")


def switch_on(db: Session, user, actor_id: int) -> None:
    """Turns a login back on. Old sessions stay ended; the idle clock restarts. Caller commits."""
    moment = utc_now()
    user.is_active = True
    db.flush()

    def work(session):
        _row(session, user.id, moment).last_seen_at = moment
        session.flush()
    _guarded(db, work)
    log_event(db, user.id, "turned_on", actor_id)


def sweep(db: Session, now: datetime | None = None) -> list[int]:
    """Turns off every staff login that has gone unused too long. Returns their ids. Commits."""
    from app.models import User
    if idle_limit_days() <= 0:
        return []
    moment = now or utc_now()
    turned_off = []
    users = [u for u in db.query(User).filter(User.is_active.is_(True), User.role != "owner").all() if _real(u)]
    known = set(last_seen(db))
    for user in users:
        if is_idle(db, user, moment):
            switch_off(db, user, None, f"Unused for more than {idle_limit_days()} days")
            turned_off.append(user.id)
    if turned_off or any(u.id not in known for u in users):  # also saves the start of new clocks
        db.commit()
    return turned_off


def sweep_now_and_then(db: Session) -> None:
    """Called on page loads; looks for idle logins at most once an hour."""
    clock = time.monotonic()
    if _last_sweep[0] and clock - _last_sweep[0] < SWEEP_EVERY_SECONDS:
        return
    _last_sweep[0] = clock
    try:
        sweep(db)
    except SQLAlchemyError as exc:
        db.rollback()
        log.warning("staff_access sweep skipped: %s", exc.__class__.__name__)


def when_label(moment: datetime | None) -> str:
    """Phoenix time, like "Dec 1, 5:35 AM"."""
    from zoneinfo import ZoneInfo
    if moment is None:
        return ""
    local = _aware(moment).astimezone(ZoneInfo("America/Phoenix"))
    return local.strftime("%b %-d, %-I:%M %p")


def last_seen(db: Session) -> dict[int, datetime]:
    def work(session):
        return {row.user_id: _aware(row.last_seen_at) for row in session.query(StaffAccess).all() if row.last_seen_at}
    return _guarded(db, work, {}) or {}


def recent_log(db: Session, limit: int = 15) -> list[StaffAccessLog]:
    def work(session):
        return session.query(StaffAccessLog).order_by(StaffAccessLog.at.desc(), StaffAccessLog.id.desc()).limit(limit).all()
    return _guarded(db, work, []) or []
