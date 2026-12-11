"""The shops table. Imperial Auto Care is shop 1. Migration: migrations/20261129_shops.sql."""
from datetime import datetime

from sqlalchemy import DDL, Boolean, Column, DateTime, Integer, String, Text, event

from app.database import Base

KINDS = {"shop": "Shop with bays", "mobile": "Mobile only", "both": "Shop and mobile"}


class Shop(Base):
    __tablename__ = "shops"
    id = Column(Integer, primary_key=True)
    slug = Column(String(64), unique=True, nullable=False)
    name = Column(String(128), nullable=False)
    kind = Column(String(16), nullable=False, default="shop", server_default="shop")
    phone = Column(String(32))
    timezone = Column(String(64), nullable=False, default="America/Phoenix", server_default="America/Phoenix")
    track_arrivals = Column(Boolean, nullable=False, default=False, server_default="false")  # phone location logs leave/arrive on mobile jobs
    is_test = Column(Boolean, nullable=False, default=False, server_default="false")
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    settings_json = Column(Text)  # per-shop rates, tax, hours and branding (phase 2)
    created_at = Column(DateTime, default=datetime.utcnow)


# A fresh database (tests, preview copies) starts with Imperial as shop 1, as the migration does.
event.listen(Shop.__table__, "after_create",
             DDL("INSERT INTO shops (id, slug, name, kind, timezone, track_arrivals, is_test, is_active) "
                 "VALUES (1, 'imperial', 'Imperial Auto Care', 'both', 'America/Phoenix', false, false, true)"))
event.listen(Shop.__table__, "after_create",
             DDL("SELECT setval(pg_get_serial_sequence('shops', 'id'), 1)").execute_if(dialect="postgresql"))
