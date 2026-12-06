"""Owner-managed staff logins. Logins are turned off, never deleted, so history stays."""
import logging
import re

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import get_current_user, hash_password
from app.database import get_db
from app.models import User
from app.permissions import ROLES
from app.security import UserMfa

router = APIRouter()
log = logging.getLogger("uvicorn.error")
MIN_PASSWORD = 12
MAX_PASSWORD_BYTES = 72
USERNAME = re.compile(r"[a-z0-9][a-z0-9_.-]{2,63}")
MESSAGES = {
    "created": "Login created. Share the temporary password in person. They'll set their own at first sign-in.",
    "reset": "Password reset. Two-step login was cleared, and they'll set a new password at next sign-in.",
    "off": "Login turned off.",
    "on": "Login turned back on.",
    "tech": "Tech added. They're in the Tech dropdown on every job, and job links text to their cell.",
    "name": "Name saved.",
    "saved": "Saved.",
    "links_only": "Saved. Their login is off now; job links text to their cell.",
    "tips_on": "Tips are back on. They'll see the Guide next time they open a page.",
    "tips_off": "Tips turned off for that login.",
}
ERRORS = {
    "username": "Use 3 or more lowercase letters or numbers for the username.",
    "taken": "That username is already in use.",
    "password": f"Passwords need at least {MIN_PASSWORD} characters.",
    "role": "Choose a role.",
    "missing": "That login could not be found.",
    "techs_off": "Adding techs by cell isn't switched on yet.",
    "tips_unavailable": "Tips aren't switched on yet, or that login isn't an Office Coordinator.",
}


def password_ok(password: str) -> bool:
    return len(password) >= MIN_PASSWORD and len(password.encode("utf-8")) <= MAX_PASSWORD_BYTES


def _back(key: str, error: bool = False):
    return RedirectResponse(f"/settings?{'user_error' if error else 'user_saved'}={key}#team", status_code=303)


def _said(request: Request, text: str):
    """A message that isn't one of the fixed ones (a tech form's own problem), shown once on Settings."""
    request.session["team_note"] = text[:200]
    return RedirectResponse("/settings?user_error=note#team", status_code=303)


def _owner(request: Request, db: Session) -> User:
    user = get_current_user(request, db)
    if user.role != "owner":
        raise HTTPException(403, "Only the owner can manage logins.")
    return user


def _staff(db: Session, user_id: int) -> User | None:
    target = db.get(User, user_id)
    return None if target is None or target.role == "owner" else target


@router.post("/settings/users/create")
def create(request: Request, full_name: str = Form(default=""), username: str = Form(...), password: str = Form(...),
           role: str = Form(...), db: Session = Depends(get_db)):
    owner = _owner(request, db)
    name = username.strip().lower()
    if not USERNAME.fullmatch(name):
        return _back("username", True)
    if role not in ROLES:
        return _back("role", True)
    if not password_ok(password):
        return _back("password", True)
    from app.tenancy import all_shops
    with all_shops():  # user names are unique across every shop
        taken = db.query(User).filter(User.username == name).first()
    if taken:
        return _back("taken", True)
    db.add(User(username=name, full_name=full_name.strip()[:128] or None, password_hash=hash_password(password),
                role=role, is_active=True, must_change_password=True))
    db.commit()
    log.info("staff_created by=%s role=%s", owner.id, role)
    return _back("created")


@router.post("/settings/users/{user_id}/reset-password")
def reset_password(user_id: int, request: Request, new_password: str = Form(...), db: Session = Depends(get_db)):
    owner = _owner(request, db)
    target = _staff(db, user_id)
    if target is None:
        return _back("missing", True)
    if not password_ok(new_password):
        return _back("password", True)
    target.password_hash, target.must_change_password = hash_password(new_password), True
    from app import tech_links
    tech_links.give_back_login(db, target)  # a reset turns a links-only tech back into a login
    mfa = db.get(UserMfa, target.id)
    if mfa is not None:  # the usual reason for a reset is a lost phone
        db.delete(mfa)
    db.commit()
    log.info("staff_reset by=%s user=%s", owner.id, target.id)
    return _back("reset")


def _set_active(request: Request, db: Session, user_id: int, active: bool):
    owner = _owner(request, db)
    target = _staff(db, user_id)
    if target is None:
        return _back("missing", True)
    target.is_active = active
    db.commit()
    log.info("staff_active by=%s user=%s active=%s", owner.id, target.id, active)
    return _back("on" if active else "off")


@router.post("/settings/users/{user_id}/delete")
def turn_off(user_id: int, request: Request, db: Session = Depends(get_db)):
    return _set_active(request, db, user_id, False)


@router.post("/settings/users/{user_id}/activate")
def turn_on(user_id: int, request: Request, db: Session = Depends(get_db)):
    return _set_active(request, db, user_id, True)


@router.post("/settings/users/add-tech")
def add_tech(request: Request, full_name: str = Form(""), phone: str = Form(""), company: str = Form(""),
             db: Session = Depends(get_db)):
    """A tech who gets jobs by text (an outside tech, or one who doesn't need a login)."""
    from app import tech_links
    owner = _owner(request, db)
    if not tech_links.ready(db):
        return _back("techs_off", True)
    try:
        user = tech_links.add_tech(db, full_name, phone, company, owner.username)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _said(request, str(exc))
    log.info("tech_added by=%s user=%s", owner.id, user.id)
    return _back("tech")


@router.post("/settings/users/{user_id}/edit")
def edit(user_id: int, request: Request, full_name: str = Form(""), phone: str = Form(""), company: str = Form(""),
         links_only: str = Form(""), db: Session = Depends(get_db)):
    """The owner fixes a name (their own too) and a tech's cell, company and links-only switch."""
    from app import tech_links
    owner = _owner(request, db)
    target = db.get(User, user_id)
    if target is None:
        return _back("missing", True)
    try:
        if target.role == "tech" and tech_links.ready(db):
            said = tech_links.edit(db, target, full_name, phone, company, links_only == "on", owner.username)
        else:
            name = " ".join(full_name.split())[:128]
            if not name:
                raise ValueError("Type a name.")
            target.full_name, said = name, "name"
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _said(request, str(exc))
    log.info("staff_edited by=%s user=%s change=%s", owner.id, target.id, said)
    return _back(said)


# ---------------------------------------------------------------- guided tips (app/staff_guide.py)

def _local(path: str) -> str:
    path = (path or "").strip()
    if not path.startswith("/") or path.startswith("//") or "\\" in path or "://" in path:
        return "/dashboard"
    return path[:300]


@router.post("/settings/guide")
def my_tips(request: Request, on: str = Form(...), next_page: str = Form(default="/dashboard", alias="next"),
            db: Session = Depends(get_db)):
    """An office login turns its own tips on or off. Anyone else is refused."""
    from app import staff_guide
    user = get_current_user(request, db)
    if not staff_guide.for_role(user):
        raise HTTPException(403, "Tips are only for Office Coordinator logins.")
    if not staff_guide.set_on(db, user.id, on == "1", user.username):
        raise HTTPException(409, "Tips aren't switched on yet.")
    return RedirectResponse(_local(next_page), status_code=303)


@router.post("/settings/users/{user_id}/guide")
def team_tips(user_id: int, request: Request, on: str = Form(...), db: Session = Depends(get_db)):
    """The owner turns an office login's tips back on (or off) from Settings, Team."""
    from app import staff_guide
    owner = _owner(request, db)
    member = db.get(User, user_id)
    if member is None:
        return _back("missing", error=True)
    if not staff_guide.for_role(member) or not staff_guide.set_on(db, member.id, on == "1", owner.username):
        return _back("tips_unavailable", error=True)
    return _back("tips_on" if on == "1" else "tips_off")
