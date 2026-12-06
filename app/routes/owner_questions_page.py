"""Questions page (/questions).

The owner sees everything waiting on his answer: Claude's questions and staff questions (an office
or admin login, like Julie), "customer waiting" ones first, each marked with who asked. Answering
records his words; Claude's go back to Claude, a staff question's go back to whoever asked it.

A staff login sees its own questions for him: his answers to read ("Got it, clear") and the ones still
waiting ("Take back"), plus a box to ask a new one. The same Ask form sits on a job and a customer file.

Nothing here contacts a customer or anyone else.
"""
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app import owner_inbox, owner_questions
from app.auth import get_current_user
from app.database import get_db
from app.models import User
from app.routes.imperial_tasks import require_tasks_enabled
from app.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
BACKS = ("/questions", "/dashboard")
STAFF_ROLES = ("office", "admin")


def require_owner(request: Request, db: Session = Depends(get_db)) -> User:
    user = get_current_user(request, db)
    if user.role != "owner":
        raise HTTPException(403, "Questions are for the owner.")
    return user


DONE = {"suggestion": "Saved. It moved to In progress.", "change": "Saved on the change.",
        "send": "Marked handled. Nothing was sent."}


def require_staff(request: Request, db: Session = Depends(get_db)) -> User:
    user = get_current_user(request, db)
    if user.role not in STAFF_ROLES:
        raise HTTPException(403, "Only an office or admin login asks the owner questions here.")
    return user


def require_reader(request: Request, db: Session = Depends(get_db)) -> User:
    user = get_current_user(request, db)
    if user.role != "owner" and user.role not in STAFF_ROLES:
        raise HTTPException(403, "Your login doesn't have access to this.")
    return user


def _back(value: str | None) -> str:
    """Where to land after asking: a job, a customer file, or the Questions page. Nothing off-site."""
    value = (value or "").strip()
    path = urlsplit(value).path if value.startswith("/") and not value.startswith("//") else ""
    if path == "/questions" or path.startswith(("/ro/", "/customers/")) and path.rstrip("/").split("/")[-1].isdigit():
        return path
    return "/questions"


@router.get("/questions", response_class=HTMLResponse)
def questions_page(request: Request, saved: int = 0, sent_q: int = 0, done: str = "", db: Session = Depends(get_db),
                   user: User = Depends(require_reader), _on: bool = Depends(require_tasks_enabled)):
    now = owner_questions.utc_now()
    if user.role != "owner":
        mine = owner_questions.staff_lists(db, user)
        return templates.TemplateResponse("questions_staff.html", {
            "request": request, "user": user, "asked": sent_q, "owner_first": owner_questions.owner_first_name(),
            "answered": mine["answered"], "waiting": mine["waiting"],
            "done": done,
        })
    changes = owner_inbox.change_data(fetch=True)
    questions = [owner_questions.to_json(t, now) for t in owner_questions.waiting(db)]
    others = owner_inbox.waiting(db, now, changes)
    groups = []
    for kind, title in (("Text not sent", "Customer texts that didn't go out"), ("Suggestion", "Ideas to approve or pass"),
                        ("Change", "Changes waiting on your yes"), ("Review", "Wording to review")):
        rows = [i for i in others if i["kind"] == kind]
        if rows:
            groups.append({"kind": kind, "title": title, "items": rows})
    answered = [owner_questions.to_json(t, now) for t in owner_questions.recently_answered(db)]
    saved_q = next((q for q in answered if q["question_id"] == saved), None) if saved else None
    return templates.TemplateResponse("questions.html", {
        "request": request, "user": user, "saved": saved, "saved_q": saved_q, "done": DONE.get(done, ""),
        "waiting": questions, "groups": groups, "waiting_total": len(questions) + len(others),
        "changes_error": (changes or {}).get("error") if changes is not None else "Changes couldn't be loaded.",
        "in_progress": owner_inbox.in_progress(db, now, changes),
        "pending": owner_inbox.pending(db, now),
        "answered": [q for q in answered if q["status"] == "picked_up"],
    })


@router.post("/questions/ask")
def ask_question(question: str = Form(""), about: str = Form(""), customer_waiting: str = Form(""),
                 back: str = Form("/questions"), db: Session = Depends(get_db), user: User = Depends(require_staff),
                 _on: bool = Depends(require_tasks_enabled)):
    back = _back(back)
    link = back if back != "/questions" else None
    try:
        task, _created = owner_questions.staff_ask(db, user, question, about, link, bool(customer_waiting))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    anchor = "#ask-owner" if back != "/questions" else f"#mine-{task.id}"
    return RedirectResponse(f"{back}?sent_q={task.id}{anchor}", status_code=303)


@router.post("/questions/{question_id}/take-back")
def take_back(question_id: int, db: Session = Depends(get_db), user: User = Depends(require_staff),
              _on: bool = Depends(require_tasks_enabled)):
    try:
        owner_questions.take_back(db, question_id, user)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return RedirectResponse("/questions?done=taken#waiting", status_code=303)


@router.post("/questions/{question_id}/clear")
def clear_answer(question_id: int, db: Session = Depends(get_db), user: User = Depends(require_staff),
                 _on: bool = Depends(require_tasks_enabled)):
    try:
        owner_questions.clear(db, question_id, user)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return RedirectResponse("/questions?done=cleared#answered", status_code=303)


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
