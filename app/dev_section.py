"""The owner's Developer section: one place for everything about building and running the app.

Tabs: Changes (/changes), Fix list (/problems), Suggestions (/suggestions), Health
(/developer/health) and Logs & access (/developer/access). Each tab keeps its own page and
address, so old links and bookmarks still work; the sidebar shows one Developer link.

Every count is best-effort: a count that can't be read is left off, never shown as zero.
Platform-owner tool. DEV_SECTION=off (set on every other shop in the SaaS copy) hides the
whole section and its pages answer 404; that shop's owner sees What's new instead, and
everyone keeps the Report a problem button. Unset or "on" keeps it, as at Imperial.
"""
import os

from fastapi import HTTPException
from sqlalchemy.orm import Session


def enabled() -> bool:
    return (os.environ.get("DEV_SECTION") or "on").strip().lower() not in ("off", "0", "false", "no")


def require(user) -> None:
    """Developer pages: the owner, and only where the section is on. Elsewhere they don't exist."""
    if not enabled():
        raise HTTPException(404, "Not found.")
    if getattr(user, "role", None) != "owner":
        raise HTTPException(403, "The Developer section is owner-only.")


TABS = (
    ("changes", "Changes", "/changes"),
    ("fixes", "Fix list", "/problems"),
    ("suggestions", "Suggestions", "/suggestions"),
    ("health", "Health", "/developer/health"),
    ("access", "Logs & access", "/developer/access"),
)
PATHS = tuple(path for _, _, path in TABS) + ("/developer",)


def is_dev_path(path: str) -> bool:
    return any(path == p or path.startswith(p.rstrip("/") + "/") or path.startswith(p + "?") for p in PATHS)


def _changes_waiting() -> int | None:
    from app import change_review
    try:
        data = change_review.fetch()
        sections = change_review.grouped(data["changes"], change_review.decisions())
        return sum(len(s["changes"]) for s in sections if s["key"] in change_review.WAITING_KEYS)
    except Exception:
        return None


def _fixes_open(db: Session) -> int | None:
    try:
        from app.routes import imperial_tasks
        return len(imperial_tasks.problem_reports(db))
    except Exception:
        db.rollback()
        return None


def _suggestions_waiting(db: Session) -> int | None:
    try:
        from app import suggestions
        return len(suggestions.page_groups(db)["waiting"])
    except Exception:
        db.rollback()
        return None


def _health_problems(db: Session) -> int | None:
    try:
        from app import system_health
        return len(system_health.report(db)["problems"])
    except Exception:
        db.rollback()
        return None


def counts(db: Session) -> dict:
    return {"changes": _changes_waiting(), "fixes": _fixes_open(db), "suggestions": _suggestions_waiting(db),
            "health": _health_problems(db), "access": None}


def tabs(db: Session, active: str) -> list[dict]:
    """The tab row for a Developer page. A tab's count shows only when something there needs a look."""
    n = counts(db)
    return [{"key": key, "label": label, "href": href, "active": key == active, "count": n.get(key)}
            for key, label, href in TABS]


def first_needing_look(db: Session) -> str:
    """Where /developer opens: the first tab with something waiting, else Changes."""
    n = counts(db)
    for key, _, href in TABS:
        if n.get(key):
            return href
    return "/changes"
