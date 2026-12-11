"""What each staff role can reach. Anything not listed is refused."""
import re

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User

ROLES = {"admin": "Admin", "office": "Office Coordinator", "tech": "Technician"}
PUBLIC = ("/site", "/t", "/login", "/logout", "/status", "/sign", "/webhooks", "/internal", "/healthz", "/readyz", "/live/overlay", "/owner-setup", "/.well-known", "/sw.js", "/offline")
OWNER_ONLY = ("/finance", "/changes", "/settings/users", "/settings/phone-times", "/settings/business", "/settings/security-privacy", "/alerts",
              # The mailbox setup stays the owner's; reading and answering mail is open to the office.
              "/mail/settings", "/mail/connect", "/mail/oauth", "/mail/disconnect")
ADMIN_ONLY = ("/live", "/dispatch/sending", "/dispatch/policies")
OFFICE = ("/my-day", "/board", "/dashboard", "/questions", "/customers", "/vehicles", "/ro", "/appointments", "/invoices", "/estimates", "/dispatch", "/ai", "/settings", "/uhaul", "/messages", "/notifications", "/app", "/scans", "/mail")
TECH_READ = re.compile(r"^/(my-day|board(/panel|/manage)?|ro(/board|/|/\d+(/vehicles|/attachments/\d+|/scans/\d+|/ai-review/\d+(/status)?)?)?|vehicles/\d+|appointments/?|appointments/calendar|uhaul(/\d+)?|settings(/security)?|app/pulse|app/push/key)$")
TECH_WRITE = re.compile(r"^/(board/todos(/\d+)?|board/timers(/[0-9a-f]{1,16})?|board/clock/\d+|ro/\d+/(clock|update-status|update-notes|report(/\d+/delete)?|add-line-item|add-package|lines/\d+/(complete|reopen)|attachments|scans(/\d+/kind)?|inspection(/checklist)?|receipts|parts/\d+/arrived|trip/(step|where|times|arrived)|ai-review(/\d+/(approve|reject|retry|cancel))?)|uhaul/\d+/(step|where|arrived)|ai/[a-z-]+/\d+|settings/change-password|settings/security/(start|confirm|disable)|app/push/(subscribe|unsubscribe|test))$")
PASSWORD_CHANGE_PATHS = ("/settings", "/settings/change-password", "/logout")


def _under(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in prefixes)


def allowed(role: str | None, method: str, path: str) -> bool:
    if path == "/" or _under(path, PUBLIC) or role == "owner":
        return True
    if method == "POST" and path == "/problems":  # the Report a problem button shows for every login
        return True
    if _under(path, OWNER_ONLY):
        return False
    if role == "admin":
        return True
    if _under(path, ADMIN_ONLY):
        return False
    if role == "office":
        return _under(path, OFFICE)
    return bool((TECH_READ if method in ("GET", "HEAD") else TECH_WRITE).match(path))


def _redirect(location: str) -> HTTPException:
    return HTTPException(status_code=303, headers={"Location": location})


def role_gate(request: Request, db: Session = Depends(get_db)):
    """Runs before every page. Each route still checks that someone is signed in."""
    user_id = request.session.get("user_id")
    if not user_id:
        return
    user = db.get(User, user_id)
    if user is None:
        return
    path = request.url.path
    if user.is_active is False:
        request.session.clear()
        raise _redirect("/login")
    if user.must_change_password and not _under(path, PUBLIC) and path not in PASSWORD_CHANGE_PATHS:
        raise _redirect("/settings?change=1")
    if user.role == "tech" and path == "/dashboard":
        raise _redirect("/my-day")
    if not allowed(user.role, request.method, path):
        raise HTTPException(status_code=403, detail="Your login doesn't have access to this.")
