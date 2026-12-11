"""Owner-only Suggestions page (/suggestions): Claude's improvement ideas, each waiting on Approve or Pass.

Approving hands the idea back to Claude through the assistant connector (list_suggestions); it
changes nothing in the shop by itself, and anything Claude builds still needs his usual okay to go
live. Nothing here contacts a customer or anyone else.
"""
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app import dev_section, suggestions
from app.database import get_db
from app.models import User
from app.routes.imperial_tasks import require_tasks_enabled
from app.routes.owner_questions_page import require_owner
from app.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
SAVED = {"approve": "approved", "pass": "passed", "bring_back": "back", "approve_all": "approved_all"}


@router.get("/suggestions", response_class=HTMLResponse)
def suggestions_page(request: Request, saved: str = "", area: str = "", db: Session = Depends(get_db),
                     user: User = Depends(require_owner), _on: bool = Depends(require_tasks_enabled)):
    dev_section.require(user)
    groups = suggestions.page_groups(db)
    area = area if area in suggestions.AREAS else ""
    areas_waiting = {}
    for s in groups["waiting"]:
        if s["area"]:
            areas_waiting[s["area"]] = areas_waiting.get(s["area"], 0) + 1
    if area:
        groups["waiting"] = [s for s in groups["waiting"] if s["area"] == area]
    return templates.TemplateResponse("suggestions.html", {
        "request": request, "user": user, "saved": saved if saved in SAVED.values() else "",
        "area": area, "areas": suggestions.AREAS, "areas_waiting": areas_waiting, **groups,
        "dev_tabs": dev_section.tabs(db, "suggestions"),
    })


@router.post("/suggestions/approve-all")
def approve_all(ids: list[int] = Form(default=[]), db: Session = Depends(get_db),
                user: User = Depends(require_owner), _on: bool = Depends(require_tasks_enabled)):
    if not ids:
        raise HTTPException(422, "Nothing to approve.")
    suggestions.approve_all(db, ids[:100], f"owner:{user.id}")
    return RedirectResponse("/suggestions?saved=approved_all#approved", status_code=303)


@router.post("/suggestions/{suggestion_id}")
def decide(suggestion_id: int, move: str = Form(""), note: str = Form(""), area: str = Form(""), back: str = Form(""),
           db: Session = Depends(get_db), user: User = Depends(require_owner),
           _on: bool = Depends(require_tasks_enabled)):
    try:
        suggestions.decide(db, suggestion_id, move, f"owner:{user.id}", note)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if back == "/questions":  # tapped on Questions for you: go back there
        return RedirectResponse(f"/questions?done=suggestion#in-progress", status_code=303)
    keep = f"&area={area}" if area in suggestions.AREAS else ""
    return RedirectResponse(f"/suggestions?saved={SAVED[move]}{keep}#suggestion-{suggestion_id}", status_code=303)
