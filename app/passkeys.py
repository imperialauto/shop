"""Passkeys (Face ID, Touch ID, a phone or a security key) for staff sign-in and the money pages.

A passkey can stand in for the 6-digit code at sign-in, and the money pages (/finance) ask for one again
every few minutes. Production migration: migrations/20261130_user_passkeys.sql (apply before deploying).
"""
import base64
import os
import time
from urllib.parse import urlsplit

from fastapi import Request
from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Session

from app.database import Base

RP_NAME = "Imperial Operations"
CHALLENGE_SECONDS = 5 * 60
MONEY_PREFIXES = ("/finance",)


class UserPasskey(Base):
    __tablename__ = "user_passkeys"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    credential_id = Column(String(512), nullable=False, unique=True)
    public_key = Column(Text, nullable=False)
    sign_count = Column(BigInteger, nullable=False, default=0)
    name = Column(String(60), nullable=False, default="Passkey")
    transports = Column(String(120))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_used_at = Column(DateTime(timezone=True))


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def from_b64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def user_passkeys(db: Session, user_id: int) -> list[UserPasskey]:
    return db.query(UserPasskey).filter(UserPasskey.user_id == user_id).order_by(UserPasskey.id).all()


def has_passkey(db: Session, user_id: int) -> bool:
    return db.query(UserPasskey.id).filter(UserPasskey.user_id == user_id).first() is not None


def has_second_step(db: Session, user_id: int) -> bool:
    """An authenticator app or a passkey."""
    from app.routes.account_security import confirmed_mfa
    return confirmed_mfa(db, user_id) is not None or has_passkey(db, user_id)


def _control(key: str, fallback):
    try:
        from app import security_controls
        return security_controls.value(key)
    except Exception:
        return fallback


def two_step_required() -> bool:
    return bool(_control("require_two_step", True))


def money_needs_passkey() -> bool:
    return bool(_control("passkey_for_money", True))


def money_window_seconds() -> int:
    return int(_control("money_passkey_minutes", 15)) * 60


def is_money_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in MONEY_PREFIXES)


def passkey_fresh(request: Request, now: float | None = None) -> bool:
    used = request.session.get("passkey_at")
    moment = time.time() if now is None else now
    return isinstance(used, (int, float)) and moment - used <= money_window_seconds()


def mark_passkey_used(request: Request) -> None:
    request.session["passkey_at"] = time.time()


def rp_id(request: Request) -> str:
    """The site the passkey belongs to: PASSKEY_RP_ID, else the address the page was opened at."""
    return os.getenv("PASSKEY_RP_ID", "").strip().lower() or (request.url.hostname or "localhost").lower()


def expected_origins(request: Request) -> list[str]:
    """Where the browser may say the request came from. PASSKEY_ORIGINS (comma-separated) wins."""
    configured = [o.strip().rstrip("/") for o in os.getenv("PASSKEY_ORIGINS", "").split(",") if o.strip()]
    if configured:
        return configured
    scheme = (request.headers.get("x-forwarded-proto", "").split(",")[0].strip() or request.url.scheme).lower()
    host = request.headers.get("host") or request.url.netloc
    origins = [f"{scheme}://{host}"]
    if scheme == "http" and os.getenv("RAILWAY_ENVIRONMENT"):
        origins.append(f"https://{host}")  # Railway ends https before the app sees it
    return origins


def save_challenge(request: Request, kind: str, challenge: bytes, user_id: int) -> None:
    request.session["webauthn"] = {"kind": kind, "challenge": b64url(challenge), "user": user_id, "at": time.time()}


def take_challenge(request: Request, kind: str, user_id: int) -> bytes | None:
    """The waiting challenge for this step and user. Each challenge works once."""
    pending = request.session.pop("webauthn", None)
    if (not isinstance(pending, dict) or pending.get("kind") != kind or pending.get("user") != user_id
            or time.time() - float(pending.get("at", 0)) > CHALLENGE_SECONDS):
        return None
    try:
        return from_b64url(str(pending.get("challenge", "")))
    except (ValueError, TypeError):
        return None


def safe_next(target: str | None, default: str = "/finance") -> str:
    target = (target or "").strip()
    parts = urlsplit(target)
    if not target.startswith("/") or target.startswith("//") or "\\" in target or parts.scheme or parts.netloc:
        return default
    return target
