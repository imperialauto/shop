"""Adding, using and removing passkeys. The browser does the Face ID / Touch ID part (static/passkeys.js)."""
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session
from webauthn import (generate_authentication_options, generate_registration_options, options_to_json,
                      verify_authentication_response, verify_registration_response)
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                      ResidentKeyRequirement, UserVerificationRequirement)

from app import passkeys
from app.auth import after_login, get_current_user, login_user
from app.database import get_db
from app.models import User
from app.passkeys import UserPasskey
from app.routes.account_security import _pending_user, client_key, confirmed_mfa
from app.security import limiter
from app.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))
log = logging.getLogger("uvicorn.error")

FAILED = "That passkey didn't work. Try again, or use your 6-digit code."


def _descriptors(db: Session, user_id: int) -> list[PublicKeyCredentialDescriptor]:
    return [PublicKeyCredentialDescriptor(id=passkeys.from_b64url(p.credential_id)) for p in passkeys.user_passkeys(db, user_id)]


def _options_response(options) -> JSONResponse:
    return JSONResponse(json.loads(options_to_json(options)), headers={"Cache-Control": "no-store"})


async def _credential(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "Send the passkey reply as JSON.")
    return body


def _check(db: Session, request: Request, user: User, credential: dict, kind: str) -> UserPasskey | None:
    """Verifies a passkey sign-in reply against the waiting challenge. Updates its counter when it passes."""
    challenge = passkeys.take_challenge(request, kind, user.id)
    stored = db.query(UserPasskey).filter(UserPasskey.user_id == user.id,
                                          UserPasskey.credential_id == str(credential.get("id", ""))).first()
    if challenge is None or stored is None:
        return None
    try:
        verified = verify_authentication_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=passkeys.rp_id(request),
            expected_origin=passkeys.expected_origins(request),
            credential_public_key=passkeys.from_b64url(stored.public_key),
            credential_current_sign_count=int(stored.sign_count or 0), require_user_verification=True)
    except Exception as exc:  # the library raises several error types for a bad reply
        log.info("passkey_rejected user=%s kind=%s reason=%s", user.id, kind, type(exc).__name__)
        return None
    stored.sign_count = verified.new_sign_count
    stored.last_used_at = datetime.now(timezone.utc)
    db.commit()
    return stored


# Adding a passkey (signed in)

@router.post("/settings/passkeys/register/options")
def register_options(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    options = generate_registration_options(
        rp_id=passkeys.rp_id(request), rp_name=passkeys.RP_NAME, user_name=user.username,
        user_id=str(user.id).encode(), user_display_name=user.full_name or user.username,
        exclude_credentials=_descriptors(db, user.id),
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED, user_verification=UserVerificationRequirement.REQUIRED))
    passkeys.save_challenge(request, "register", options.challenge, user.id)
    return _options_response(options)


@router.post("/settings/passkeys/register")
async def register_finish(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    body = await _credential(request)
    challenge = passkeys.take_challenge(request, "register", user.id)
    if challenge is None:
        return JSONResponse({"error": "That took too long. Try adding the passkey again."}, status_code=400)
    try:
        verified = verify_registration_response(
            credential=body.get("credential") or {}, expected_challenge=challenge, expected_rp_id=passkeys.rp_id(request),
            expected_origin=passkeys.expected_origins(request), require_user_verification=True)
    except Exception as exc:
        log.info("passkey_add_rejected user=%s reason=%s", user.id, type(exc).__name__)
        return JSONResponse({"error": "This device's passkey couldn't be checked. Try again."}, status_code=400)
    credential_id = passkeys.b64url(verified.credential_id)
    if db.query(UserPasskey.id).filter(UserPasskey.credential_id == credential_id).first():
        return JSONResponse({"error": "That passkey is already added."}, status_code=400)
    transports = (body.get("credential") or {}).get("response", {}).get("transports") or []
    name = " ".join(str(body.get("name") or "").split())[:60] or "Passkey"
    db.add(UserPasskey(user_id=user.id, credential_id=credential_id, public_key=passkeys.b64url(verified.credential_public_key),
                       sign_count=verified.sign_count, name=name,
                       transports=",".join(str(t) for t in transports if isinstance(t, str))[:120] or None))
    db.commit()
    passkeys.mark_passkey_used(request)  # the user just proved it with Face ID / Touch ID
    log.info("passkey_added user=%s", user.id)
    return JSONResponse({"ok": True, "next": "/settings/security?added=1"})


@router.post("/settings/passkeys/{passkey_id}/remove")
def remove(passkey_id: int, request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    stored = db.get(UserPasskey, passkey_id)
    if stored is None or stored.user_id != user.id:
        return RedirectResponse("/settings/security", status_code=303)
    others = db.query(UserPasskey.id).filter(UserPasskey.user_id == user.id, UserPasskey.id != stored.id).first()
    if passkeys.two_step_required() and others is None and confirmed_mfa(db, user.id) is None:
        return RedirectResponse("/settings/security?error=last", status_code=303)
    db.delete(stored)
    db.commit()
    log.info("passkey_removed user=%s", user.id)
    return RedirectResponse("/settings/security?removed=1", status_code=303)


# Using a passkey at sign-in, in place of the 6-digit code

@router.post("/login/passkey/options")
def login_options(request: Request, db: Session = Depends(get_db)):
    user = _pending_user(request, db)
    if user is None or not passkeys.has_passkey(db, user.id):
        return JSONResponse({"error": "Sign in with your password first."}, status_code=400)
    options = generate_authentication_options(rp_id=passkeys.rp_id(request), allow_credentials=_descriptors(db, user.id),
                                              user_verification=UserVerificationRequirement.REQUIRED)
    passkeys.save_challenge(request, "login", options.challenge, user.id)
    return _options_response(options)


@router.post("/login/passkey")
async def login_finish(request: Request, db: Session = Depends(get_db)):
    user = _pending_user(request, db)
    if user is None:
        return JSONResponse({"error": "Sign in with your password first.", "next": "/login"}, status_code=400)
    keys = (f"mfa:{user.id}", client_key(request))
    if limiter.locked(*keys):
        return JSONResponse({"error": "Too many tries. Wait a few minutes, then try again."}, status_code=429)
    body = await _credential(request)
    if _check(db, request, user, body.get("credential") or {}, "login") is None:
        limiter.record(*keys)
        return JSONResponse({"error": FAILED}, status_code=401)
    limiter.clear(*keys)
    remember = bool((request.session.pop("pending_mfa", None) or {}).get("remember"))
    login_user(request, user, remember=remember)
    passkeys.mark_passkey_used(request)
    return JSONResponse({"ok": True, "next": after_login(request, "/my-day" if user.role == "tech" else "/dashboard")})


# Confirming with a passkey before the money pages

@router.get("/settings/passkeys/confirm", response_class=HTMLResponse)
def confirm_page(request: Request, next: str = "/finance", db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    return templates.TemplateResponse("passkey_confirm.html", {
        "request": request, "user": user, "next": passkeys.safe_next(next),
        "has_passkey": passkeys.has_passkey(db, user.id)})


@router.post("/settings/passkeys/confirm/options")
def confirm_options(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if not passkeys.has_passkey(db, user.id):
        return JSONResponse({"error": "Add a passkey first."}, status_code=400)
    options = generate_authentication_options(rp_id=passkeys.rp_id(request), allow_credentials=_descriptors(db, user.id),
                                              user_verification=UserVerificationRequirement.REQUIRED)
    passkeys.save_challenge(request, "confirm", options.challenge, user.id)
    return _options_response(options)


@router.post("/settings/passkeys/confirm")
async def confirm_finish(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    keys = (f"mfa:{user.id}", client_key(request))
    if limiter.locked(*keys):
        return JSONResponse({"error": "Too many tries. Wait a few minutes, then try again."}, status_code=429)
    body = await _credential(request)
    if _check(db, request, user, body.get("credential") or {}, "confirm") is None:
        limiter.record(*keys)
        return JSONResponse({"error": "That passkey didn't work. Try again."}, status_code=401)
    limiter.clear(*keys)
    passkeys.mark_passkey_used(request)
    return JSONResponse({"ok": True, "next": passkeys.safe_next(str(body.get("next") or ""))})

