"""Owner-only Questions page (/questions): what Claude is waiting on him to answer, oldest first.

Answering records his words and hands them back to Claude through the assistant connector.
Nothing here contacts a customer or anyone else.
"""
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app import owner_questions
from app.auth import get_current_user
from app.database import get_db
from app.models import User
from app.routes.imperial_tasks import require_tasks_enabled
from app.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
BACKS = ("/questions", "/dashboard")


def require_owner(request: Request, db: Session = Depends(get_db)) -> User:
    user = get_current_user(request, db)
    if user.role != "owner":
        raise HTTPException(403, "Questions are for the owner.")
    return user


@router.get("/questions", response_class=HTMLResponse)
def questions_page(request: Request, saved: int = 0, db: Session = Depends(get_db),
                   user: User = Depends(require_owner), _on: bool = Depends(require_tasks_enabled)):
    now = owner_questions.utc_now()
    return templates.TemplateResponse("questions.html", {
        "request": request, "user": user, "saved": saved,
        "waiting": [owner_questions.to_json(t, now) for t in owner_questions.waiting(db)],
        "answered": [owner_questions.to_json(t, now) for t in owner_questions.recently_answered(db)],
    })


@router.post("/questions/{question_id}")
def answer_question(question_id: int, answer: str = Form(""), back: str = Form("/questions"),
                    db: Session = Depends(get_db), user: User = Depends(require_owner),
                    _on: bool = Depends(require_tasks_enabled)):
    try:
        owner_questions.answer(db, question_id, answer, f"owner:{user.id}")
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    back = back if back in BACKS else "/questions"
    anchor = "#questions" if back == "/dashboard" else f"#answered-{question_id}"
    return RedirectResponse(f"{back}?saved={question_id}{anchor}", status_code=303)
