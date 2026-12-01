"""Phone alerts (Web Push): one row per browser or Home Screen app that said yes to alerts.

Production migration: migrations/20261130_push_subscriptions.sql (not auto-applied; needs the owner's yes).
The table is only expected once VAPID keys are set (see app/web_push.py).
"""
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text

from app.database import Base

TABLE = "push_subscriptions"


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
