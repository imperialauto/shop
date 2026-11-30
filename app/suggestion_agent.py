"""Suggestions tools for the assistant connector (scope "board").

Claude adds an improvement idea for the owner to Approve or Pass, reads back which ones he
approved, and marks them started or built as it works on them. Claude can never approve or pass
an idea for him. Every change is logged in agent_actions. Nothing here contacts anyone.
See app/suggestions.py.
"""
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field

from app import agent_keys, suggestions


class SuggestionAdd(BaseModel):
    title: str = Field(min_length=6, max_length=160, description="The idea in a few plain words, like \"Text the "
                       "customer when a mobile job is done\". The same idea in other words matches an existing one.")
    why: str = Field(min_length=10, max_length=1200, description="Why it helps him, in one to three sentences: "
                     "time or money saved, mistakes avoided. Specific, in his words, no tech talk.")
    effort: Literal["quick", "small", "medium", "big"] | None = Field(default=None, description="Rough effort: quick "
                                                                       "(under an hour), small (a few hours), medium "
                                                                       "(about a day), big (several days).")
    area: Literal["dashboard", "website", "automation", "money", "costs", "shop", "customers", "iphone",
                  "security"] | None = Field(default=None, description="What it's about.")
    came_from: str | None = Field(default=None, max_length=200, description="What prompted it, like \"Shop supplies "
                                  "change (PR 274)\" or \"Explorer job #12\".")


class SuggestionList(BaseModel):
    include_passed: bool = Field(default=True, description="Also list the titles he passed on, so you don't "
                                 "suggest them again.")


class SuggestionUpdate(BaseModel):
    suggestion_id: int = Field(gt=0)
    status: Literal["building", "built", "withdrawn"] = Field(description="building once you start an approved "
                                                              "idea; built when it's done (his usual okay still "
                                                              "decides if it goes live); withdrawn to take back one "
                                                              "still waiting on him that no longer makes sense.")
    note: str | None = Field(default=None, max_length=500, description="A few words he'll see, like \"On a test "
                             "copy, PR 290\" or \"Already done by the U-Haul change\".")


def _on():
    from app.routes.imperial_tasks import enabled

    if not enabled():
        raise HTTPException(503, "The suggestions list isn't turned on.")


def _actor(key) -> str:
    return f"agent:{key.id}"


def add(db, key, args: SuggestionAdd) -> dict:
    _on()
    try:
        task, created = suggestions.add(db, _actor(key), args.title, args.why, args.effort, args.area, args.came_from)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from None
    if created:
        agent_keys.record(db, key, "suggestion_added", "imperial_task", task.id, task.title)
        db.commit()
        note = "It's on his Suggestions page waiting for Approve or Pass. Nothing was sent to anyone."
    elif suggestions.stage(task) == suggestions.PASSED:
        note = "He already passed on this idea, so it wasn't added again. Don't bring it up unless he asks."
    else:
        note = "This idea is already on the list; nothing was added."
    return {"suggestion": suggestions.to_json(task), "created": created,
            "waiting_total": suggestions.waiting_count(db), "note": note}


def list_suggestions(db, args: SuggestionList) -> dict:
    _on()
    out = {
        "approved_to_build": [suggestions.to_json(t) for t in suggestions.by_status(db, suggestions.APPROVED)],
        "building": [suggestions.to_json(t) for t in suggestions.by_status(db, suggestions.BUILDING)],
        "waiting_on_owner": [suggestions.to_json(t) for t in suggestions.by_status(db, suggestions.SUGGESTED)],
        "counts": suggestions.counts(db),
    }
    if args.include_passed:
        out["passed_titles"] = [t.title for t in suggestions.by_status(db, suggestions.PASSED, newest_first=True)]
    return out


def update(db, key, args: SuggestionUpdate) -> dict:
    _on()
    task = suggestions.find(db, args.suggestion_id, lock=True)
    if task is None:
        raise HTTPException(404, "That suggestion isn't on the list.")
    try:
        changed = suggestions.claude_update(db, task, args.status, _actor(key), args.note)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from None
    if changed:
        agent_keys.record(db, key, f"suggestion_{args.status}", "imperial_task", task.id, task.title)
        db.commit()
    db.refresh(task)
    return {"suggestion": suggestions.to_json(task), "changed": changed}
