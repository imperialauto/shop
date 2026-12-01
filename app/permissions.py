"""What each staff role can reach. Anything not listed is refused."""
import re
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app import passkeys
from app.database import get_db
from app.models import User

ROLES = {"admin": "Admin", "office": "Office Coordinator", "tech": "Technician"}
PUBLIC = ("/site", "/login", "/logout", "/status", "/sign", "/webhooks", "/internal", "/healthz", "/readyz", "/live/overlay", "/owner-setup", "/.well-known", "/sw.js", "/offline")
OWNER_ONLY = ("/finance", "/changes", "/settings/users", "/settings/phone-times", "/settings/business", "/settings/security-privacy", "/alerts", "/mail")
ADMIN_ONLY = ("/live", "/dispatch/sending", "/dispatch/policies")
OFFICE = ("/my-day", "/board", "/dashboard", "/customers", "/vehicles", "/ro", "/appointments", "/invoices", "/estimates", "/dispatch", "/ai", "/settings", "/uhaul", "/messages", "/notifications", "/app")
TECH_READ = re.compile(r"^/(my-day|board(/panel|/manage)?|ro(/board|/|/\d+(/vehicles|/attachments/\d+|/ai-review/\d+(/status)?)?)?|vehicles/\d+|appointments/?|appointments/calendar|uhaul(/\d+)?|settings(/security)?|app/pulse|app/push/key)$")
TECH_WRITE = re.compile(r"^/(board/todos(/\d+)?|board/timers(/[0-9a-f]{1,16})?|board/clock/\d+|ro/\d+/(clock|update-status|update-notes|add-line-item|add-package|lines/\d+/(complete|reopen)|attachments|inspection(/checklist)?|receipts|parts/\d+/arrived|trip/(step|where|times|arrived)|ai-review(/\d+/(approve|reject|retry|cancel))?)|uhaul/\d+/(step|where|arrived)|ai/[a-z-]+/\d+|settings/change-password|settings/security/(start|confirm|disable)|settings/passkeys/(register(/options)?|\d+/remove)|app/push/(subscribe|unsubscribe|test))$")
PASSWORD_CHANGE_PATHS = ("/settings", "/settings/change-password", "/logout")
# Someone who must still set up two-step login can reach only these.
SECOND_STEP_SETUP_PATHS = ("/settings/security", "/settings/security/start", "/settings/security/confirm",
                           "/settings/passkeys/register/options", "/settings/passkeys/register", "/logout")


def _under(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in prefixes)


def allowed(role: str | None, method: str, path: str) -> bool:
    if path == "/" or _under(path, PUBLIC) or role == "owner":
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
    from app import staff_access
    if staff_access.session_ended(request, db, user):
        request.session.clear()
        raise _redirect("/login")
    # Like the owner's login controls, access removal keeps working in read-only mode.
    if staff_access.is_idle(db, user):
        staff_access.switch_off(db, user, None, f"Unused for more than {staff_access.idle_limit_days()} days")
        db.commit()
        request.session.clear()
        raise _redirect("/login")
    if staff_access.record_seen(db, user):
        db.commit()
    staff_access.sweep_now_and_then(db)
    if user.must_change_password and not _under(path, PUBLIC) and path not in PASSWORD_CHANGE_PATHS:
        raise _redirect("/settings?change=1")
    if (not _under(path, PUBLIC) and path not in SECOND_STEP_SETUP_PATHS and passkeys.two_step_required()
            and not passkeys.has_second_step(db, user.id)):
        raise _redirect("/settings/security?setup=1")
    if user.role == "tech" and path == "/dashboard":
        raise _redirect("/my-day")
    if not allowed(user.role, request.method, path):
        raise HTTPException(status_code=403, detail="Your login doesn't have access to this.")
    if passkeys.is_money_path(path) and passkeys.money_needs_passkey() and not passkeys.passkey_fresh(request):
        raise _redirect("/settings/passkeys/confirm?next=" + quote(request.url.path + (("?" + request.url.query) if request.url.query else ""), safe=""))
