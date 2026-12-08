"""The bell: every alert the dashboard raises, in one list the owner can clear.

Alerts used to sit in the middle of Home. They are gathered here instead: system problems,
texting stopped, items waiting for review, jobs that need a look and questions waiting on
the owner. Each one has a key built from what it says, so clearing it hides that exact
alert; if the problem changes or comes back with new words, it shows again. Cleared keys
live in business settings, so no new table is needed. Reading never changes anything.
"""
import hashlib
import json
import time
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app import business_settings

SETTING = "notifications_cleared"
KEEP_CLEARED = 400  # oldest cleared keys drop off past this
COUNT_SECONDS = 60  # the bell's number is cached this long per person
_count_cache: dict = {}


def _key(*parts) -> str:
    text = "|".join(str(p) for p in parts)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _who(ro) -> str:
    c = getattr(ro, "customer", None)
    if c is None:
        return ""
    if c.customer_type == "fleet" and c.fleet_name:
        return c.fleet_name
    return " ".join(p for p in (c.first_name, c.last_name) if p)


def collect(db: Session, user) -> list[dict]:
    """Every alert this person should see, most urgent first. Each: key, kind, tone, title, detail, link."""
    role = getattr(user, "role", None)
    if role == "tech":
        return []
    items: list[dict] = []
    if role in ("owner", "admin"):
        try:
            from app import dev_section, system_health
            link = "/developer/health" if dev_section.enabled() else "/dashboard"
            for c in system_health.report(db)["problems"]:
                items.append({"key": _key("health", c["name"], c["detail"]), "kind": "System", "tone": "red",
                              "title": c["name"], "detail": c["detail"], "link": link})
        except Exception:
            db.rollback()
    if role in ("owner", "admin", "office"):
        try:
            from app import send_failures
            failed = send_failures.recent(db)
            if failed:
                names = ", ".join(dict.fromkeys(f["name"] for f in failed[:3]))
                items.append({"key": _key("sendfail", *[f["id"] for f in failed]), "kind": "Texting", "tone": "red",
                              "title": f"{len(failed)} customer text{'s' if len(failed) != 1 else ''} didn't go out",
                              "detail": f"To {names}. Open Needs you to reply or call.",
                              "link": "/dashboard/inbox#texts-not-sent"})
        except Exception:
            db.rollback()
    try:
        from app.sending_pause import is_paused
        if is_paused(db):
            items.append({"key": _key("paused"), "kind": "Texting", "tone": "red", "title": "All texting is stopped",
                          "detail": "Nothing goes to customers or you until you resume it on the Needs you page.",
                          "link": "/dashboard/inbox"})
    except Exception:
        db.rollback()
    if role == "owner":
        try:
            from app import security_controls
            for title in security_controls.pending_review_titles():
                items.append({"key": _key("review", title), "kind": "Review", "tone": "gold", "title": title,
                              "detail": "Waiting for your review. Nothing is blocked.",
                              "link": "/settings/security-privacy#review"})
        except Exception:
            pass
        try:
            from app import owner_questions
            from app.routes import imperial_tasks
            if imperial_tasks.enabled():
                card = owner_questions.home_card(db, limit=20) or {"items": []}
                for q in card["items"]:
                    when = f"asked {q['waiting']}" if q.get("waiting") else "waiting on your answer"
                    detail = f"From {q['from']}" + (" · customer waiting" if q.get("urgent") else "") + f" · {when}"
                    items.append({"key": _key("question", q["question_id"]), "kind": "Question", "tone": "purple",
                                  "title": q["question"], "detail": detail,
                                  "link": f"/questions#question-{q['question_id']}"})
        except Exception:
            db.rollback()
    if role in ("office", "admin"):
        try:
            from app import owner_questions
            from app.routes import imperial_tasks
            if imperial_tasks.enabled():
                owner = owner_questions.owner_first_name()
                for q in owner_questions.staff_lists(db, user)["answered"][:20]:
                    items.append({"key": _key("answer", q["question_id"], q["answer"]), "kind": "Answer", "tone": "gold",
                                  "title": f"{owner} answered: {q['answer']}", "detail": q["question"],
                                  "link": f"/questions#mine-{q['question_id']}"})
        except Exception:
            db.rollback()
    try:
        from app.routes import imperial_tasks
        if imperial_tasks.enabled():
            for t in imperial_tasks.fixed_for(db, user):
                items.append({"key": _key("fixed", t.id), "kind": "Fixed", "tone": "gold",
                              "title": f"Fixed: {t.title}", "detail": "The problem you reported was marked fixed.",
                              "link": "/problems?fixed=1" if role == "owner" else "/notifications"})
    except Exception:
        db.rollback()
    try:
        from app import job_flags
        for ro, flags in job_flags.open_jobs_with_flags(db, 20):
            first = flags[0]
            more = f" (+{len(flags) - 1} more)" if len(flags) > 1 else ""
            label = f"Job #{ro.id}" + (f" · {_who(ro)}" if _who(ro) else "")
            items.append({"key": _key("flag", ro.id, first["message"]), "kind": "Job",
                          "tone": "amber" if first["severity"] == "warn" else "gray",
                          "title": label, "detail": first["message"] + more, "link": f"/ro/{ro.id}#job-flags"})
    except Exception:
        db.rollback()
    return items


def cleared(db: Session) -> dict:
    """Cleared keys and when, read straight from this database session."""
    try:
        row = db.get(business_settings.BusinessSetting, SETTING)
        text = row.value if row else business_settings.raw(SETTING)
        data = json.loads(text or "{}")
    except Exception:  # table missing or bad text: nothing counts as cleared
        db.rollback()
        return {}
    return data if isinstance(data, dict) else {}


def visible(db: Session, user) -> tuple[list[dict], int]:
    """(alerts not cleared, how many were cleared and are still current)."""
    gone = cleared(db)
    every = collect(db, user)
    shown = [i for i in every if i["key"] not in gone]
    return shown, len(every) - len(shown)


def _save(db: Session, data: dict, actor: str) -> None:
    if len(data) > KEEP_CLEARED:
        data = dict(sorted(data.items(), key=lambda kv: kv[1])[-KEEP_CLEARED:])
    business_settings.save(db, SETTING, data, actor)
    db.commit()
    business_settings.clear_cache()
    _count_cache.clear()


def clear(db: Session, keys: list[str], actor: str) -> int:
    data = cleared(db)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    new = [k for k in keys if k and k not in data]
    for k in new:
        data[k] = now
    if new:
        _save(db, data, actor)
    return len(new)


def restore(db: Session, actor: str) -> None:
    """Brings every cleared alert back (the page's Show cleared)."""
    if cleared(db):
        _save(db, {}, actor)


def bell_count(user) -> int:
    """Number on the bell. Cached a minute per person so every page stays fast."""
    uid = getattr(user, "id", None)
    if uid is None or getattr(user, "role", None) == "tech":
        return 0
    hit = _count_cache.get(uid)
    now = time.monotonic()
    if hit and now - hit[0] < COUNT_SECONDS:
        return hit[1]
    count = 0
    try:
        from app.database import SessionLocal
        with SessionLocal() as db:
            count = len(visible(db, user)[0])
    except Exception:
        count = 0
    _count_cache[uid] = (now, count)
    return count
