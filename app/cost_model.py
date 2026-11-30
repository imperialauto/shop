"""Recurring costs: every subscription, service and pay-per-use charge the shop (or the owner) keeps paying.

The owner's Money page already holds bills he pays by hand (rent, power, loans). This table holds the rest:
yearly plans, card-charged subscriptions and pay-per-use charges like texts and AI calls, so the Costs page
can show one live monthly total. Amounts are whole cents; a per-use price is in millionths of a dollar so a
$0.0079 text segment fits. Nothing here cancels or changes a real subscription.

usage_counts holds this server's own count of pay-per-use calls, one row per meter per month.
Production migration: migrations/20261129_recurring_costs.sql (not auto-applied).
"""
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, Date, DateTime, Integer, String, UniqueConstraint

from app.database import Base

# How often a cost is charged. per_use is billed on how much was used (texts, API calls).
BILLINGS = ("weekly", "monthly", "quarterly", "yearly", "per_use")
COST_CATEGORIES = ("software", "phone", "internet", "hosting", "ai", "data", "insurance", "loan", "utilities",
                   "fees", "vehicle", "storage", "marketing", "other")
STATUSES = ("active", "paused", "canceled")
SOURCES = ("typed", "bank", "gmail", "quickbooks", "bills")


def utc_now():
    return datetime.now(timezone.utc)


class RecurringCost(Base):
    __tablename__ = "recurring_costs"
    id = Column(Integer, primary_key=True)
    name = Column(String(80), nullable=False)
    scope = Column(String(12), nullable=False, default="business")
    category = Column(String(16), nullable=False, default="other")
    billing = Column(String(10), nullable=False, default="monthly")
    amount_cents = Column(Integer, nullable=False, default=0)  # per charge; for per_use, the fixed base each month
    unit_micros = Column(Integer, nullable=False, default=0)   # per_use price of one unit, in millionths of a dollar
    unit_label = Column(String(24))                            # "text", "call", "AI reply"
    meter = Column(String(24))                                 # a live counter on this server, see usage_meter.METERS
    units_typed = Column(Integer)                              # this month's use when there is no live counter
    next_charge = Column(Date)
    last_charged_on = Column(Date)
    last_charged_cents = Column(Integer)
    status = Column(String(10), nullable=False, default="active")
    confirmed = Column(Boolean, nullable=False, default=True)
    source = Column(String(12), nullable=False, default="typed")
    note = Column(String(200))
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    ended_on = Column(Date)
    to_cut = Column(Boolean, nullable=True, default=False)   # he marked it to cut; only a flag, changes nothing


class UsageCount(Base):
    """How many paid calls this server made for one meter in one month (YYYY-MM, Phoenix time)."""
    __tablename__ = "usage_counts"
    id = Column(Integer, primary_key=True)
    meter = Column(String(24), nullable=False)
    month = Column(String(7), nullable=False)
    count = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    __table_args__ = (UniqueConstraint("meter", "month", name="uq_usage_counts_meter_month"),)
