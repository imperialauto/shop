"""Shops (tenants) for selling Imperial Operations to other shops and mobile mechanics.

Imperial Auto Care is shop 1. Every scoped record carries shop_id. While MULTI_SHOP_ENABLED
is not "true" nothing is filtered, so the app behaves exactly as a one-shop app.

When it is on:
- a signed-in request sees only its own shop's records (customers, vehicles, jobs, money,
  appointments, logins); a record of another shop reads as not found;
- new records are stamped with the request's shop;
- a request with no shop (public site, background jobs) works as shop 1.

Production migration: migrations/20261129_shops.sql (not auto-applied; owner approval required,
apply BEFORE deploying code that has the shop_id columns).
"""
import os
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import Column, ForeignKey, Integer, event
from sqlalchemy.orm import Session, declared_attr, with_loader_criteria

DEFAULT_SHOP_ID = 1
SITE_PREFIX = "/site"  # public website pages, including booking and instant price
_current: ContextVar = ContextVar("imperial_shop_id", default=None)
_unscoped: ContextVar = ContextVar("imperial_all_shops", default=False)


def enabled() -> bool:
    return os.getenv("MULTI_SHOP_ENABLED", "").strip().lower() == "true"


def current_shop_id() -> int:
    return _current.get() or DEFAULT_SHOP_ID


def other_shop() -> bool:
    """True when the request belongs to a shop other than Imperial, which has no shop line of its own yet."""
    return enabled() and current_shop_id() != DEFAULT_SHOP_ID


@contextmanager
def use_shop(shop_id: int | None):
    token = _current.set(int(shop_id) if shop_id else None)
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def all_shops():
    """Look across every shop: sign-in by user name, unique-name checks, platform admin pages."""
    token = _unscoped.set(True)
    try:
        yield
    finally:
        _unscoped.reset(token)


class ShopScoped:
    """Mixin: the record belongs to one shop."""

    @declared_attr
    def shop_id(cls):
        return Column(Integer, ForeignKey("shops.id"), nullable=False, index=True,
                      default=current_shop_id, server_default=str(DEFAULT_SHOP_ID))


@event.listens_for(Session, "do_orm_execute")
def _only_this_shop(state):
    if not enabled() or _unscoped.get():
        return
    if not (state.is_select or state.is_update or state.is_delete):
        return
    if state.is_column_load or state.is_relationship_load:
        return  # follows from a parent that was already scoped
    shop_id = current_shop_id()
    state.statement = state.statement.options(
        with_loader_criteria(ShopScoped, lambda cls: cls.shop_id == shop_id, include_aliases=True))


@event.listens_for(Session, "before_flush")
def _stamp_new_records(session, flush_context, instances):
    if not enabled():
        return
    shop_id = current_shop_id()
    for obj in session.new:
        if isinstance(obj, ShopScoped) and getattr(obj, "shop_id", None) is None:
            obj.shop_id = shop_id


class ShopMiddleware:
    """Sets the request's shop from the signed-in session. Must sit inside SessionMiddleware."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        session = scope.get("session") or {}
        shop_id = session.get("shop_id") if enabled() else None
        if enabled() and session.get("site_shop") and str(scope.get("path", "")).startswith(SITE_PREFIX):
            shop_id = session.get("site_shop")  # the public site of the shop chosen at /s/<slug>
        token = _current.set(int(shop_id) if shop_id else None)
        try:
            await self.app(scope, receive, send)
        finally:
            _current.reset(token)
