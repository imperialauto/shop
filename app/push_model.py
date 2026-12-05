"""Phone alerts (Web Push): one row per browser or Home Screen app that said yes to alerts.

Production migration: migrations/20261130_push_subscriptions.sql (not auto-applied; needs the owner's yes).
The table is only expected once VAPID keys are set (see app/web_push.py).
"""
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text

from app.database import Base

TABLE = "push_subscriptions"
KEYS_TABLE = "push_keys"


def utc_now():
    return datetime.now(timezone.utc)


class PushSubscription(Base):
    __tablename__ = TABLE
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    endpoint = Column(Text, nullable=False, unique=True)  # the push service address for this one device
    p256dh = Column(String(200), nullable=False)  # the device's public key (base64url)
    auth = Column(String(64), nullable=False)  # the device's auth secret (base64url)
    user_agent = Column(String(200))
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    last_ok_at = Column(DateTime(timezone=True))
    failed_count = Column(Integer, nullable=False, default=0, server_default="0")
    disabled_at = Column(DateTime(timezone=True))  # set when the push service says the device is gone


class PushKey(Base):
    """The dashboard's own phone-alert signing key, made on the server by the owner's Set Up button.

    One row (id 1). The private key never leaves the server: no page, log or API shows it; only the public
    half goes to phones. Used only when VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY are not set on the service.
    Production migration: migrations/20261201_push_keys.sql (not auto-applied; needs the owner's yes).
    """
    __tablename__ = KEYS_TABLE
    id = Column(Integer, primary_key=True)
    private_key = Column(Text, nullable=False)  # base64url raw P-256 private key
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
