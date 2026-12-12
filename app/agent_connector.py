"""Claude connector: the owner signs in once and Claude gets its own assistant key.

This turns the assistant API (app/routes/agent_api.py) into a remote MCP server
that Claude can add as a custom connector. The key is created by the dashboard
and handed straight to Claude's servers through the standard OAuth sign-in, so
it never passes through a chat, a text or anyone's clipboard.

How it fits together:

* GET  /.well-known/oauth-protected-resource   tells Claude where to sign in.
* GET  /.well-known/oauth-authorization-server describes the sign-in endpoints.
* POST /internal/agent/oauth/register          Claude registers itself. Only Claude's own
                                               callback addresses are accepted, so a code can
                                               never be sent to another site.
* GET  /connect/authorize                      the owner, signed in with password and two-step
                                               code as usual, sees what Claude is asking for
                                               and taps Allow or Deny.
* POST /internal/agent/oauth/token             Claude trades the one-time code (with PKCE) for
                                               an assistant key. The key is stored hashed, shows
                                               in Settings as "Claude connector" (or
                                               "Claude connector · <name>" when the owner
                                               names the connection) and can be revoked
                                               there like any other key. Reconnecting
                                               under the same name replaces that key;
                                               another name, such as a second Claude
                                               account, keeps both working.
* POST /internal/agent/mcp                     the tools Claude can call, limited to the key's
                                               scopes, with every change logged in agent_actions.

No new tables: client registrations and one-time codes are signed with SECRET_KEY
instead of stored. Everything here is off unless AGENT_API_ENABLED=true.
"""
import base64
import hashlib
import html
import json
import re
import logging
import secrets
import threading
import time
from datetime import datetime
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeSerializer, URLSafeTimedSerializer
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from app import agent_keys, board_agent, change_review, question_agent, shop_board, suggestion_agent, website_alerts
from app.auth import get_current_user
from app.config import SECRET_KEY
from app.database import get_db
from app.routes import agent_api
from app.routes.account_security import client_key
from app.routes.appointments import AppointmentInput
from app.security import limiter
from app.security_controls import CSP

log = logging.getLogger("uvicorn.error")

CONNECTOR_NAME = "Claude connector"
MAX_CONNECTIONS = agent_keys.MAX_ACTIVE_KEYS  # named Claude connections at once, e.g. one per Claude account


def connection_name(label: str = "") -> str:
    """The key name for a connection. A blank label is the plain "Claude connector"."""
    label = re.sub(r"[^A-Za-z0-9 '&.-]", "", " ".join((label or "").split()))[:24].strip()
    return f"{CONNECTOR_NAME} · {label}" if label and label.lower() != CONNECTOR_NAME.lower() else CONNECTOR_NAME


def connector_keys(db) -> list:
    """Active keys handed out through this sign-in, one per named connection."""
    return [k for k in agent_keys.active_keys(db)
            if k.name == CONNECTOR_NAME or k.name.startswith(CONNECTOR_NAME + " · ")]
MCP_PATH = "/internal/agent/mcp"
# Claude's own OAuth callback addresses. A code is only ever sent to one of these.
# The consent form must be allowed to hand the browser back to Claude; the site-wide
# policy only lets forms post to this dashboard, so Allow did nothing (Nov 21).
CONSENT_CSP = CSP.replace("form-action 'self'", "form-action 'self' https://claude.ai https://claude.com") + "; frame-ancestors 'none'"

ALLOWED_REDIRECTS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)
CODE_SECONDS = 300
MCP_CONTENT = "__mcp_content__"  # a tool returning {MCP_CONTENT: [...]} sends those MCP content blocks as is
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

_clients = URLSafeSerializer(SECRET_KEY, salt="imperial-agent-oauth-client")
_codes = URLSafeTimedSerializer(SECRET_KEY, salt="imperial-agent-oauth-code")
_used_codes: dict[str, float] = {}
_used_lock = threading.Lock()

public_router = APIRouter()   # /.well-known/...
staff_router = APIRouter()    # /connect/authorize (owner session)
api_router = APIRouter()      # /internal/agent/... (no session)


def _require_enabled():
    if not agent_keys.enabled():
        raise HTTPException(404, "Not found")


def base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}"


def _first_use(nonce: str) -> bool:
    """A one-time code works once. Codes expire after five minutes, so the memory stays small."""
    now = time.time()
    with _used_lock:
        for old in [n for n, at in _used_codes.items() if now - at > CODE_SECONDS * 2]:
            _used_codes.pop(old, None)
        if nonce in _used_codes:
            return False
        _used_codes[nonce] = now
        return True


def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": description}, status_code=status,
                        headers={"Cache-Control": "no-store"})


def _client(client_id: str | None) -> dict | None:
    try:
        data = _clients.loads(client_id or "")
    except BadSignature:
        return None
    uris = data.get("redirect_uris") if isinstance(data, dict) else None
    if not uris or any(u not in ALLOWED_REDIRECTS for u in uris):
        return None
    return data


# ---------------------------------------------------------------- discovery

def _resource_metadata(request: Request) -> dict:
    base = base_url(request)
    return {"resource": base + MCP_PATH, "authorization_servers": [base],
            "scopes_supported": list(agent_keys.SCOPES), "bearer_methods_supported": ["header"],
            "resource_name": "Imperial Operations"}


@public_router.get("/.well-known/oauth-protected-resource")
@public_router.get("/.well-known/oauth-protected-resource/internal/agent/mcp")
def protected_resource(request: Request):
    _require_enabled()
    return _resource_metadata(request)


@public_router.get("/.well-known/oauth-authorization-server")
@public_router.get("/.well-known/oauth-authorization-server/internal/agent/mcp")
def authorization_server(request: Request):
    _require_enabled()
    base = base_url(request)
    return {"issuer": base, "authorization_endpoint": base + "/connect/authorize",
            "token_endpoint": base + "/internal/agent/oauth/token",
            "registration_endpoint": base + "/internal/agent/oauth/register",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": list(agent_keys.SCOPES)}


# ---------------------------------------------------------------- registration

@api_router.post("/oauth/register", status_code=201)
async def register(request: Request):
    _require_enabled()
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _oauth_error("invalid_client_metadata", "Send JSON.")
    uris = body.get("redirect_uris") if isinstance(body, dict) else None
    if not isinstance(uris, list) or not uris or len(uris) > 4 or any(u not in ALLOWED_REDIRECTS for u in uris):
        return _oauth_error("invalid_redirect_uri", "Only Claude can connect to this dashboard.")
    name = str(body.get("client_name") or "Claude")[:64]
    client_id = _clients.dumps({"redirect_uris": uris, "name": name})
    return JSONResponse({"client_id": client_id, "client_name": name, "redirect_uris": uris,
                         "grant_types": ["authorization_code"], "response_types": ["code"],
                         "token_endpoint_auth_method": "none"}, status_code=201)


# ---------------------------------------------------------------- owner consent

PAGE = """<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow">
<title>Connect Claude</title>
<body style="background:#09090b;color:#e4e4e7;font-family:-apple-system,sans-serif;max-width:520px;margin:0 auto;padding:40px 20px">
<h1 style="font-size:22px">Let Claude use Imperial Operations?</h1>
{body}
</body>"""


def _authorize_params(source) -> dict:
    return {k: str(source.get(k) or "") for k in
            ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method", "state", "scope")}


def _check_request(params: dict) -> str | None:
    client = _client(params["client_id"])
    if client is None:
        return "This connection request didn't come from Claude."
    if params["redirect_uri"] not in client["redirect_uris"]:
        return "This connection request didn't come from Claude."
    if params["response_type"] != "code" or params["code_challenge_method"] != "S256" or len(params["code_challenge"]) < 43:
        return "This connection request is incomplete. Start again from Claude."
    return None


def _owner(request: Request, db: Session):
    user = get_current_user(request, db)
    if user.role != "owner":
        raise HTTPException(403, "Only the owner can connect Claude.")
    return user


@staff_router.get("/connect/authorize", response_class=HTMLResponse)
def authorize_page(request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    params = _authorize_params(request.query_params)
    try:
        _owner(request, db)
    except HTTPException as exc:
        if exc.status_code != 401 or _check_request(params):
            raise
        # The usual sign-in keeps only a short return address; this one carries the whole request.
        request.session["next"] = request.url.path + "?" + urlencode(params)
        return RedirectResponse("/login", status_code=303)
    problem = _check_request(params)
    if problem:
        return HTMLResponse(PAGE.format(body=f"<p>{html.escape(problem)}</p>"), status_code=400)
    asked = agent_keys.default_checked(params["scope"].split())
    client = _client(params["client_id"]) or {}
    who = html.escape(str(client.get("name") or "Claude")[:64])
    current = connector_keys(db)
    listed = "".join(
        f'<li>{html.escape(k.name)}, made {html.escape(agent_keys._aware(k.created_at).strftime("%b %-d, %Y"))}</li>'
        for k in current)
    replaces = (f'<p style="color:#fbbf24">Claude connections already working here:</p><ul>{listed}</ul>'
                '<p style="color:#a1a1aa">Give this one the same name as a connection above to replace it. '
                'Give it a new name, like the name of your other Claude account, to keep both working.</p>') if current else ""
    default_label = "" if not current else ("Second account" if len(current) == 1 else "")
    name_box = ('<label style="display:block;margin:14px 0">Name this connection '
                f'<input name="label" maxlength="24" value="{html.escape(default_label)}" '
                'placeholder="Leave blank for Claude connector" style="display:block;width:100%;min-height:40px;margin-top:6px"></label>')
    warning = (f'<p style="font-weight:600">Asked by: {who}</p>'
               '<p style="color:#fbbf24">Only tap Allow if you just pressed Connect in your own Claude app. '
               'If you got here from a link someone sent you, tap Deny.</p>' + replaces)
    hidden = "".join(f'<input type="hidden" name="{k}" value="{html.escape(v)}">' for k, v in params.items())
    boxes = "".join(
        f'<label style="display:block;margin:10px 0"><input type="checkbox" name="scopes" value="{s}"'
        f'{" checked" if s in asked else ""}> {html.escape(label)}</label>' for s, label in agent_keys.SCOPES.items())
    days = "".join(f'<option value="{d}"{" selected" if d == agent_keys.DEFAULT_EXPIRY_DAYS else ""}>{d} days</option>'
                   for d in agent_keys.EXPIRY_DAYS)
    body = (
        '<p style="color:#a1a1aa">Claude will get its own key for this dashboard. It can only do what you tick here. '
        'It can never invoice, charge a card, see finances, or change logins or settings. Recording a deposit a customer already paid, closing out jobs and changing your prices stay off unless you tick them. It texts customers only '
        'if you tick the approval link box, and then only a job\'s approval link, from the shop line. '
        'Every change it makes is listed in Settings, where you can turn it off any time.</p>'
        f'{warning}<form method="post" action="/connect/authorize">{hidden}{name_box}{boxes}'
        f'<p>Key lasts <select name="days">{days}</select></p>'
        '<button name="decision" value="allow" style="min-height:48px;padding:0 28px;font-size:16px;font-weight:700;background:#d4a853;border:0;border-radius:10px">Allow</button> '
        '<button name="decision" value="deny" style="min-height:48px;padding:0 20px;font-size:16px;background:#27272a;color:#e4e4e7;border:0;border-radius:10px">Deny</button>'
        '</form>')
    return HTMLResponse(PAGE.format(body=body), headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                                         "Content-Security-Policy": CONSENT_CSP})


@staff_router.post("/connect/authorize")
async def authorize_decision(request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    owner = _owner(request, db)
    form = await request.form()
    params = _authorize_params(form)
    problem = _check_request(params)
    if problem:
        return HTMLResponse(PAGE.format(body=f"<p>{html.escape(problem)}</p>"), status_code=400)
    redirect = params["redirect_uri"]
    if form.get("decision") != "allow":
        return RedirectResponse(redirect + "?" + urlencode({"error": "access_denied", "state": params["state"]}), status_code=303)
    scopes = agent_keys.clean_scopes(form.getlist("scopes"))
    try:
        days = int(form.get("days", agent_keys.DEFAULT_EXPIRY_DAYS))
    except ValueError:
        days = 0
    if not scopes or days not in agent_keys.EXPIRY_DAYS:
        return HTMLResponse(PAGE.format(body="<p>Tick at least one thing Claude may do, then try again from Claude.</p>"), status_code=400)
    name = connection_name(str(form.get("label", "")))
    current = connector_keys(db)
    if name.lower() not in {k.name.lower() for k in current} and len(current) >= MAX_CONNECTIONS:
        return HTMLResponse(PAGE.format(body=f"<p>{MAX_CONNECTIONS} Claude connections are already working here. "
                                             "Revoke one in Settings, or reuse one of their names, then try again from Claude.</p>"),
                            status_code=400)
    code = _codes.dumps({"c": hashlib.sha256(params["client_id"].encode()).hexdigest(), "r": redirect,
                         "p": params["code_challenge"], "s": scopes, "d": days, "u": owner.id, "k": name,
                         "n": secrets.token_urlsafe(16)})
    log.info("assistant_connector_approved by_user=%s scopes=%s days=%s", owner.id, " ".join(scopes), days)
    return RedirectResponse(redirect + "?" + urlencode({"code": code, "state": params["state"]}), status_code=303)


# ---------------------------------------------------------------- token

@api_router.post("/oauth/token")
async def token(request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    throttle = "agent:" + client_key(request)
    if limiter.locked(throttle):
        return _oauth_error("invalid_grant", "Too many failed attempts. Wait a few minutes.", 429)
    form = await request.form()
    if form.get("grant_type") != "authorization_code":
        return _oauth_error("unsupported_grant_type", "Only authorization_code is supported.")
    try:
        data = _codes.loads(str(form.get("code", "")), max_age=CODE_SECONDS)
    except (BadSignature, SignatureExpired):
        limiter.record(throttle)
        return _oauth_error("invalid_grant", "The code is invalid or expired.")
    verifier = str(form.get("code_verifier", ""))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    client_hash = hashlib.sha256(str(form.get("client_id", "")).encode()).hexdigest()
    if (not secrets.compare_digest(challenge, data["p"]) or not secrets.compare_digest(client_hash, data["c"])
            or form.get("redirect_uri") != data["r"]):
        limiter.record(throttle)
        return _oauth_error("invalid_grant", "The code doesn't match this request.")
    if not _first_use(data["n"]):
        return _oauth_error("invalid_grant", "That code was already used.")
    # Reconnecting under the same name replaces that connection's key; other named connections keep working.
    name = data.get("k") or CONNECTOR_NAME
    for old in connector_keys(db):
        if old.name.lower() == name.lower():
            agent_keys.revoke(db, old.id, data["u"])
    try:
        key, raw = agent_keys.issue(db, data["u"], name, data["s"], data["d"])
    except ValueError as exc:
        return _oauth_error("invalid_grant", str(exc))
    log.info("assistant_key_issued id=%s prefix=%s by_user=%s via=connector", key.id, key.key_prefix, data["u"])
    seconds = int((agent_keys._aware(key.expires_at) - agent_keys.utc_now()).total_seconds())
    return JSONResponse({"access_token": raw, "token_type": "Bearer", "expires_in": seconds,
                         "scope": " ".join(key.scope_list)}, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


# ---------------------------------------------------------------- MCP tools

class _Id(BaseModel):
    customer_id: int = Field(gt=0)


class _Job(BaseModel):
    job_id: int = Field(gt=0)


class _Search(BaseModel):
    query: str = Field(default="", max_length=100, description="Name, phone number, fleet name or email. Blank lists the newest.")


class _Vehicle(agent_api.VehicleIn):
    customer_id: int = Field(gt=0)


class _Lines(BaseModel):
    job_id: int = Field(gt=0)
    lines: list[agent_api.LineIn] = Field(min_length=1, max_length=60)


class _JobStatus(agent_api.JobStatusIn):
    job_id: int = Field(gt=0)


class _LineEdit(agent_api.LineUpdate):
    job_id: int = Field(gt=0)
    line_id: int = Field(gt=0, description="The line's id from get_job.")


class _LineRemove(BaseModel):
    job_id: int = Field(gt=0)
    line_id: int = Field(gt=0, description="The line's id from get_job.")


class _LineApproval(agent_api.LineApprovalIn):
    job_id: int = Field(gt=0)


class _Deposit(agent_api.DepositIn):
    job_id: int = Field(gt=0)


class _VehicleRef(BaseModel):
    vehicle_id: int = Field(gt=0)


class _LinkOpens(BaseModel):
    job_id: int = Field(gt=0)
    open_count: int = Field(ge=0, description="The right count of times the customer opened the link. Can only go down.")
    last_opened_at: str = Field(default="", max_length=40, description="When the customer last really opened it "
                                "(ISO time, UTC). Blank keeps it, or clears it when open_count is 0.")
    reason: str = Field(min_length=3, max_length=300, description="Why, for the audit log (e.g. a link preview counted).")


class _PastLine(BaseModel):
    description: str = Field(min_length=1, max_length=2000)
    item_type: str = Field(default="labor", pattern="^(labor|part|sublet|misc)$")
    quantity: float = Field(default=1, gt=0, le=1000)
    unit_price: float = Field(ge=0, le=100000)
    taxable: bool = False


class _PastWork(BaseModel):
    customer_id: int = Field(gt=0)
    vehicle_id: int = Field(gt=0)
    done_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="The day the work was done (shop time).")
    summary: str = Field(min_length=3, max_length=500, description="What was done, in a few words.")
    lines: list[_PastLine] = Field(min_length=1, max_length=40)
    paid: float = Field(default=0, ge=0, le=100000)
    method: str = Field(default="", max_length=32, description="How it was paid (quickbooks, zelle, cash, ...).")
    reference: str = Field(default="", max_length=128, description="Receipt or transaction id, e.g. the QuickBooks sales receipt.")
    paid_on: str = Field(default="", max_length=10, description="The day the money came in; blank = the work day.")
    mileage: int | None = Field(default=None, ge=0, le=2000000)


class _Empty(BaseModel):
    pass


class _Prices(agent_api.PricesIn):
    pass


class _CustomerUpdate(agent_api.CustomerUpdate):
    customer_id: int = Field(gt=0)


class _Decisions(BaseModel):
    since: datetime | None = Field(default=None, description="ISO time to look back to, e.g. 2026-11-22T14:00:00-07:00. "
                                   "Blank means the last 24 hours; at most 14 days back.")
    include_staff: bool = Field(default=False, description="Also list yes/no recorded by shop staff in person or by phone.")


class _WebsiteActivity(BaseModel):
    since: datetime | None = Field(default=None, description="ISO time to look back to, e.g. 2026-11-25T09:00:00-07:00. "
                                   "Blank means the last 24 hours; at most 14 days back.")


class _SendApproval(BaseModel):
    job_id: int = Field(gt=0)
    offer_snap: bool = Field(default=False, description="Add the line offering Snap Finance.")
    message: str | None = Field(default=None, max_length=1200,
                                description="Wording of the text, signed as the owner would. Blank uses the dashboard's "
                                "standard approval text.")


class _CloseOut(agent_api.CloseOutIn):
    job_id: int = Field(gt=0)


class _Appointment(BaseModel):
    appointment_id: int = Field(gt=0)


class _AppointmentChange(agent_api.AppointmentChangeIn):
    appointment_id: int = Field(gt=0)


class _JobNotes(agent_api.JobNotesIn):
    job_id: int = Field(gt=0)


def _call_update_customer(db, key, a: _CustomerUpdate):
    data = a.model_dump(exclude_unset=True)
    customer_id = data.pop("customer_id")
    return agent_api.update_customer(customer_id, agent_api.CustomerUpdate(**data), db, key)


def _call_edit_line(db, key, a: _LineEdit):
    data = a.model_dump(exclude_unset=True)
    job_id, line_id = data.pop("job_id"), data.pop("line_id")
    return agent_api.update_line(job_id, line_id, agent_api.LineUpdate(**data), db, key)


def _call_estimate_pdf(db, key, a: _Job):
    """The PDF itself as an embedded file, plus the job page's print link for the owner's own browser."""
    from app import approval_links, estimate_pdf
    from app.models import RepairOrder

    ro = db.get(RepairOrder, a.job_id)
    if ro is None:
        raise HTTPException(404, "Job not found.")
    pdf = estimate_pdf.build(ro)
    link = f"{approval_links.base_url()}/ro/{ro.id}/estimate.pdf"
    info = {"job_id": ro.id, "filename": estimate_pdf.filename(ro), "bytes": len(pdf),
            "print_link": link, "totals": estimate_pdf.totals(ro),
            "note": "The print link opens the PDF on the dashboard (staff sign-in needed) to print from the browser. "
                    "Nothing was sent to anyone."}
    return {MCP_CONTENT: [
        {"type": "text", "text": json.dumps(jsonable_encoder(info), default=str)},
        {"type": "resource", "resource": {"uri": link, "mimeType": "application/pdf",
                                          "blob": base64.b64encode(pdf).decode("ascii")}},
    ]}


class _Photo(BaseModel):
    job_id: int = Field(gt=0)
    image_base64: str = Field(min_length=8, max_length=14_000_000,
                              description="The photo (JPG, PNG, WebP or HEIC), short video (MP4, MOV, WebM) or PDF, "
                                          "base64 encoded. Up to 10 MB here; bigger videos go up from the job page.")
    filename: str | None = Field(default=None, max_length=200)
    caption: str | None = Field(default=None, max_length=140, description="Short caption the customer reads.")
    line_id: int | None = Field(default=None, gt=0, description="Estimate line it shows, so it sits under that line.")
    finding: str | None = Field(default=None, max_length=80,
                                description="Inspection area it shows (e.g. Fluids and leaks), so it sits under that finding.")
    job: str | None = Field(default=None, max_length=80,
                            description="Estimate job it shows (the [Job name] on its lines, e.g. Front air struts), so it "
                                        "sits inside that job where the customer approves or declines it.")
    show_customer: bool = Field(default=False, description="True only when the owner said the customer should see it.")
    stage: Literal["before", "after"] | None = Field(
        default=None, description="Before or after the repair, for the before-and-after photos on the customer's "
                                  "repair report. Use with job so the pair sits under that repair.")


class _ReportItem(BaseModel):
    job_id: int = Field(gt=0)
    kind: Literal["note", "test", "next"] = Field(description="note: a tech note (what was found or done); test: a "
                                                              "test result; next: a recommended next step.")
    text: str = Field(min_length=1, max_length=600, description="The note, the test's name (e.g. Battery load test) "
                                                                "or the next step (e.g. Recheck the battery in six months).")
    reading: str | None = Field(default=None, max_length=120, description="A test's reading, e.g. 12.4 V, 380 of 650 CCA.")
    result: Literal["pass", "watch", "fail"] | None = Field(default=None, description="A test's result.")
    job: str | None = Field(default=None, max_length=80, description="The estimate job it belongs to ([Job name]), if any.")
    photo_id: int | None = Field(default=None, gt=0, description="A photo already on the job that shows the test "
                                                                 "(add it with add_job_photo first).")
    show_customer: bool = Field(default=True, description="New report items show on the customer's link and invoice. "
                                                          "False keeps it shop only. A note with a price, cost, PO, "
                                                          "supplier or a reminder for the shop is saved shop only anyway.")


def _call_report_item(db, key, a: _ReportItem):
    from app import job_report
    from app.models import RepairOrder

    ro = db.get(RepairOrder, a.job_id)
    if ro is None:
        raise HTTPException(404, "Job not found.")
    try:
        item = job_report.add(db, ro, a.kind, a.text, f"assistant:{key.name}", reading=a.reading or "",
                              result=a.result or "", estimate_job=a.job or "", attachment_id=a.photo_id,
                              shown=a.show_customer, share_photo=a.show_customer)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    agent_keys.record(db, key, "job.report", "repair_order", ro.id,
                      f"{a.kind} ({'customer sees it' if item.shown else 'shop only'})")
    db.commit()
    return {"job_id": ro.id, "item_id": item.id, "kind": item.kind, "shown_to_customer": item.shown,
            "hidden_because": item.hidden_reason,
            "note": "Saved on the job's repair report. Nothing was sent to anyone."
                    + (" It reads like a shop note, so it was saved shop only; the office can switch it on."
                       if item.hidden_reason else "")}


def _call_customer_link(db, key, a: _Job):
    """The job's private customer page and what it shows. Never sends it."""
    from app import customer_links
    from app.models import RepairOrder

    ro = db.get(RepairOrder, a.job_id)
    if ro is None:
        raise HTTPException(404, "Job not found.")
    made = not ro.public_token
    customer_links.ensure_token(db, ro)
    if made:
        agent_keys.record(db, key, "customer_link.make", "repair_order", ro.id, "made the job's private link")
    db.commit()
    link = customer_links.settings(db, ro.id)
    bill = customer_links.bill(ro)
    rec = customer_links.recommended(ro)
    shared = customer_links.photos(db, ro, link["photo_notes"])["all"]
    from app import job_report
    report = job_report.items(db, ro.id)
    return {"job_id": ro.id, "url": customer_links.url(ro), "shows": link["shows"],
            "report_items_shown": sum(1 for r in report if r.shown),
            "report_items_shop_only": sum(1 for r in report if not r.shown),
            "title": bill["title"], "total": bill["total"], "paid": bill["paid"], "balance": bill["balance"],
            "waiting_on_customer_okay": bill["pending"], "recommended_total": rec["total"] if rec["lines"] else 0,
            "photos_shown": len(shared), "top_note": link["top_note"], "card_link_set": bool(link["pay_link"]),
            "opened": link["last_opened_at"], "open_count": link["open_count"],
            "expires": customer_links.expires_on(ro),
            "check_url": customer_links.url(ro) + "?check=" + customer_links.check_code(ro.id),
            "note": "Nothing was sent. The owner decides whether to text it; it opens on imperialautophx.com. Open "
                    "check_url (never url) to look at it yourself, so your look isn't counted as the customer's."}


def _call_refresh_vehicle(db, key, a: _VehicleRef):
    """Fills a vehicle's blank year/model/trim/engine (or a model marked unsure) from its VIN."""
    from app import vehicle_details
    from app.models import Vehicle
    import httpx

    vehicle = db.get(Vehicle, a.vehicle_id)
    if vehicle is None:
        raise HTTPException(404, "Vehicle not found.")
    with httpx.Client(timeout=15) as client:
        out = vehicle_details.refresh_one(db, vehicle, client)
    if out["changed"]:
        agent_keys.record(db, key, "vehicle.details", "vehicle", vehicle.id, f"filled from VIN: {', '.join(out['changed'])}")
        db.commit()
    db.refresh(vehicle)
    return {**out, "year": vehicle.year, "make": vehicle.make, "model": vehicle.model,
            "note": "Only blank fields (or a model marked to confirm) are filled; the same check runs every 6 hours."}


def _call_correct_opens(db, key, a: _LinkOpens):
    from app import customer_links
    from app.models import RepairOrder

    ro = db.get(RepairOrder, a.job_id)
    if ro is None:
        raise HTTPException(404, "Job not found.")
    when = None
    if a.last_opened_at.strip():
        try:
            when = datetime.fromisoformat(a.last_opened_at.strip().replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(422, "last_opened_at must be an ISO time.")
    before = customer_links.settings(db, ro.id)["open_count"]
    try:
        customer_links.correct_opens(db, ro.id, a.open_count, when)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    agent_keys.record(db, key, "customer_link.opens", "repair_order", ro.id,
                      f"opens {before} -> {a.open_count}: {a.reason}"[:500])
    db.commit()
    link = customer_links.settings(db, ro.id)
    return {"job_id": ro.id, "open_count": link["open_count"], "opened": link["last_opened_at"],
            "note": "Corrected. Nothing was sent to anyone."}


def _call_past_work(db, key, a: _PastWork):
    from datetime import date as _date
    from app import past_work

    try:
        ro = past_work.add(db, a.customer_id, a.vehicle_id, _date.fromisoformat(a.done_on), a.summary,
                           [ln.model_dump() for ln in a.lines], a.paid, a.method.strip().lower(), a.reference,
                           f"assistant:{key.name}", mileage=a.mileage,
                           paid_on=_date.fromisoformat(a.paid_on) if a.paid_on.strip() else None)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    agent_keys.record(db, key, "job.past_work", "repair_order", ro.id, f"{a.done_on}: {a.summary}"[:500])
    db.commit()
    from app import customer_links
    bill = customer_links.bill(ro)
    return {"job_id": ro.id, "status": ro.status, "done_on": a.done_on, "total": bill["total"], "paid": bill["paid"],
            "balance": bill["balance"],
            "note": "Added to the vehicle's history as a picked-up job. Nothing was sent, invoiced or sent to QuickBooks."}


def _call_add_photo(db, key, a: _Photo):
    from app import customer_links
    from app.models import LineItem, RepairOrder, RoAttachment
    from app.routes import ro_evidence

    ro = db.get(RepairOrder, a.job_id)
    if ro is None:
        raise HTTPException(404, "Job not found.")
    try:
        data = base64.b64decode(a.image_base64, validate=True)
    except (ValueError, TypeError):
        raise HTTPException(422, "image_base64 isn't valid base64.")
    kind = ro_evidence.sniff(data[:16])
    if not data or len(data) > ro_evidence.MAX_BYTES:
        raise HTTPException(422, "The file has to be under 10 MB.")
    if kind is None:
        raise HTTPException(422, "That isn't a photo (JPG, PNG, WebP, HEIC), video (MP4, MOV, WebM) or PDF.")
    if a.line_id is not None and db.query(LineItem).filter(
            LineItem.id == a.line_id, LineItem.repair_order_id == ro.id).first() is None:
        raise HTTPException(422, "That line isn't on this job.")
    finding = " ".join((a.finding or "").split())
    if finding and finding.casefold() not in {r.area.casefold() for r in ro_evidence.inspection_for(db, ro.id)}:
        raise HTTPException(422, "That finding isn't on this job's inspection. Use one of its areas, or leave it out.")
    job = None
    if a.job and not a.line_id and not finding:
        names = {n.casefold(): n for n in ro_evidence.jobs_on_estimate(ro)}
        job = names.get(" ".join(a.job.split()).casefold())
        if job is None:
            raise HTTPException(422, "That job isn't on this estimate. Use the [Job name] on its lines, or leave it out.")
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/heic": "heic",
           "application/pdf": "pdf", "video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm"}[kind]
    name = ((a.filename or "").rsplit("/", 1)[-1].strip() or f"photo.{ext}")[:200]
    att = RoAttachment(repair_order_id=ro.id, line_item_id=a.line_id, estimate_job=job, filename=name, content_type=kind,
                       size=len(data), data=data, visibility="customer" if a.show_customer else "internal",
                       uploaded_by=f"assistant:{key.name}"[:64])
    db.add(att)
    db.flush()
    caption = " ".join((a.caption or "").split())[:customer_links.CAPTION_MAX]
    noted = True
    if caption or finding or a.stage:
        noted = customer_links.set_photo_note(db, ro.id, att.id, caption, finding, f"assistant:{key.name}",
                                              stage=a.stage or "")
    agent_keys.record(db, key, "job.photo", "repair_order", ro.id,
                      f"{name} ({'customer sees it' if a.show_customer else 'shop only'})")
    db.commit()
    return {"job_id": ro.id, "photo_id": att.id, "shown_to_customer": a.show_customer, "line_id": a.line_id,
            "finding": finding or None, "job": job, "caption": caption or None, "stage": a.stage,
            "caption_saved": noted if (caption or finding or a.stage) else None,
            "note": "Saved on the job. Nothing was sent to anyone."
                    + ("" if noted else " The caption and finding wait for the customer-link database update.")}


def _call_search(db, key, a: _Search):
    return agent_api.search_customers(a.query, db, key)


def _call_vehicle(db, key, a: _Vehicle):
    data = a.model_dump()
    customer_id = data.pop("customer_id")
    return agent_api.add_vehicle(customer_id, agent_api.VehicleIn(**data), db, key)


def _call_job_notes(db, key, a: _JobNotes):
    data = a.model_dump()
    job_id = data.pop("job_id")
    return agent_api.update_job_notes(job_id, agent_api.JobNotesIn(**data), db, key)


class _JobVehicle(BaseModel):
    job_id: int = Field(gt=0)
    vehicle_id: int = Field(gt=0, description="One of the same customer's vehicles (get_customer lists them).")


def _note(ro, text: str) -> None:
    from app.shop_board import now_local

    line = f"{now_local().strftime('%b %-d %-I:%M %p')} (Claude): {text}"
    ro.tech_notes = f"{ro.tech_notes.rstrip()}\n{line}" if (ro.tech_notes or "").strip() else line


def _label(v) -> str:
    return " ".join(str(x) for x in (v.year, v.make, v.model) if x) or f"vehicle {v.id}"


def _call_job_vehicle(db, key, a: _JobVehicle):
    from app.models import RepairOrder, Vehicle
    from app.ro_status_policy import CLOSED_STATUSES

    ro, vehicle = db.get(RepairOrder, a.job_id), db.get(Vehicle, a.vehicle_id)
    if ro is None:
        raise HTTPException(404, "Job not found.")
    if vehicle is None or vehicle.customer_id != ro.customer_id:
        raise HTTPException(422, "That vehicle isn't one of this job's customer's vehicles.")
    if ro.status in CLOSED_STATUSES or ro.invoices:
        raise HTTPException(409, "This job is closed or invoiced; its vehicle stays as it is.")
    if ro.vehicle_id == vehicle.id:
        return {"id": ro.id, "vehicle_id": vehicle.id, "changed": False}
    old = db.get(Vehicle, ro.vehicle_id) if ro.vehicle_id else None
    ro.vehicle_id = vehicle.id
    _note(ro, f"Vehicle changed from {_label(old) if old else 'none'} to {_label(vehicle)}.")
    agent_keys.record(db, key, "job.vehicle", "repair_order", ro.id, f"vehicle {old.id if old else None} -> {vehicle.id}")
    db.commit()
    return {"id": ro.id, "vehicle_id": vehicle.id, "vehicle": _label(vehicle), "changed": True}


class _FileScan(BaseModel):
    scan_id: int = Field(gt=0)
    job_id: int = Field(gt=0)


def _call_file_scan(db, key, a: _FileScan):
    from app import scan_reports
    from app.models import RepairOrder

    scan, ro = db.get(scan_reports.ScanReport, a.scan_id), db.get(RepairOrder, a.job_id)
    if scan is None:
        raise HTTPException(404, "Scan not found.")
    if ro is None:
        raise HTTPException(404, "Job not found.")
    if scan.status == "filed" and scan.repair_order_id == ro.id:
        return {"scan_id": scan.id, "job_id": ro.id, "changed": False}
    if scan.status == "filed":
        raise HTTPException(409, f"This scan is already on job {scan.repair_order_id}; move it from that job's page.")
    have = (ro.vehicle.vin or "").strip().upper() if ro.vehicle is not None else ""
    if scan.vin and have and have != scan.vin.strip().upper():
        raise HTTPException(409, "The scan's VIN doesn't match this job's vehicle. Put the job on the right vehicle first.")
    actor = f"agent:{key.id}"
    scan_reports.file_to(db, scan, ro, actor, save_vin=True)
    scan_reports._withdraw(db, scan, actor, "Put on a job by Claude.")
    agent_keys.record(db, key, "scan.filed", "repair_order", ro.id, f"scan {scan.id}")
    db.commit()
    return {"scan_id": scan.id, "job_id": ro.id, "kind": scan.kind, "changed": True}


def _call_appointment_change(db, key, a: _AppointmentChange):
    return agent_api.change_appointment(a.appointment_id, agent_api.AppointmentChangeIn(action=a.action), db, key)


TOOLS = {
    "find_customers": ("customers:read", "Find customers by name, phone, fleet name or email (up to 25).", _Search,
                       _call_search, True),
    "get_customer": ("customers:read", "One customer with their vehicles and recent jobs.", _Id,
                     lambda db, key, a: agent_api.get_customer(a.customer_id, db, key), True),
    "add_customer": ("customers:write", "Add a customer. If the phone number is already on file, returns that customer instead.",
                     agent_api.CustomerIn, lambda db, key, a: agent_api.create_customer(a, db, key), False),
    "update_customer": ("customers:write", "Rename or fill in a customer (name, email, address, notes, fleet). "
                        "Only the fields sent change; the phone number is never changed.",
                        _CustomerUpdate, _call_update_customer, False),
    "add_vehicle": ("customers:write", "Add a vehicle to a customer. A VIN already on that customer returns the existing vehicle.",
                    _Vehicle, _call_vehicle, False),
    "get_job": ("estimates:read", "One job (repair order) with its estimate lines and its parts PO number. A PO "
                "like IAC-0021 on a parts receipt is job 21.", _Job,
                lambda db, key, a: agent_api.get_job(a.job_id, db, key), True),
    "get_customer_link": ("estimates:write", "A job's private customer link (on imperialautophx.com): the page with "
                          "their bill or estimate, ways to pay, what we found, photos and recommended next work. Returns "
                          "the link, what it shows, the total, paid and balance it shows, and when the customer last "
                          "opened it. Makes the link if the job has none. Never sends it: the owner decides whether to "
                          "text it.", _Job, _call_customer_link, False),
    "add_job_photo": ("estimates:write", "Save a photo, short video or PDF on a job, with an optional caption, the "
                      "estimate job, line or inspection finding it shows, and whether the customer sees it on their link "
                      "(show_customer, only when the owner says so; otherwise shop only). stage marks it before or "
                      "after the repair for the customer's repair report. Nothing is sent to anyone.",
                      _Photo, _call_add_photo, False),
    "add_report_item": ("estimates:write", "Add a tech note, test result (with reading, pass/watch/fail and an "
                        "optional photo) or recommended next step to a job's repair report, which the customer reads "
                        "on their link and invoice. Shows by default; anything with a price, cost, PO, supplier or a "
                        "reminder for the shop is saved shop only. Never put parts cost or internal notes here. "
                        "Nothing is sent to anyone.", _ReportItem, _call_report_item, False),
    "start_estimate": ("estimates:write", "Start a job with draft estimate lines. Nothing is sent to the customer.",
                       agent_api.EstimateIn, lambda db, key, a: agent_api.create_estimate(a, db, key), False),
    "open_job": ("estimates:write", "Open a job (repair order) for a customer's vehicle with no lines yet, "
                 "so an appointment can be booked for it. Add the vehicle first if needed; make and model may be blank.",
                 agent_api.JobIn, lambda db, key, a: agent_api.open_job(a, db, key), False),
    "add_estimate_lines": ("estimates:write", "Add draft lines to an open job that has no invoice. For money off, send a line with "
                           "item_type discount and unit_price as the positive amount off (75 for $75 off); it shows as "
                           "a discount on the approval page and invoice. A part line can carry image_url (a picture of the part) "
                           "or part_link (the supplier product page), so the shop sees what it is adding and picking "
                           "up; customers never see it. Nothing is sent to the customer.", _Lines,
                           lambda db, key, a: agent_api.add_lines(a.job_id, a.lines, db, key), False),
    "set_job_status": ("estimates:write", "Move a job (repair order) to another column on the job board: "
                       + ", ".join(agent_api.AGENT_STATUSES) + ". Same checks as the job page, so In Progress and "
                       "Parts ordered (waiting_parts, also accepted as parts_ordered) need an approved line, and Complete "
                       "(ready for pickup, also accepted as ready_for_pickup) needs approved work. cancelled (also "
                       "closed, duplicate, not_going_ahead) closes a duplicate job or a quote the customer passed on; "
                       "it leaves the board and can be reopened by moving it back to intake. "
                       "Marking Complete here sends no pickup text. Not Picked up (that can text the customer). "
                       "Optional short note on why or the next step goes in the change log. Nothing is sent to anyone.",
                       _JobStatus, lambda db, key, a: agent_api.set_job_status(
                           a.job_id, agent_api.JobStatusIn(status=a.status, note=a.note), db, key), False),
    "edit_estimate_line": ("estimates:write", "Change an estimate line on a job: description, item_type, quantity, "
                           "unit_price or taxable. Only the fields sent change; totals come back recalculated and the "
                           "change is logged on the job. Works on an open job with no invoice, except discount lines "
                           "and lines marked done. If the customer was already asked about the line (waiting, approved "
                           "or declined), it goes back to waiting on them and their approval page shows what changed; "
                           "lines nobody touched keep their approval. Nothing is sent to anyone: texting the changes "
                           "is send_approval_request, only when the owner says so.", _LineEdit,
                           _call_edit_line, False),
    "remove_estimate_line": ("estimates:write", "Remove an estimate line from a job. Same limits as "
                             "edit_estimate_line. A line the customer approved or was asked about shows to them as "
                             "removed until they next answer. Totals come back recalculated and the removal is logged "
                             "on the job. Nothing is sent to anyone.", _LineRemove,
                             lambda db, key, a: agent_api.remove_line(a.job_id, a.line_id, db, key), False),
    "set_line_approval": ("jobs:close", "Only when the owner says so: record the customer's answer on estimate "
                          "lines: approved, declined, or waiting (back to waiting on them). source is how the customer "
                          "told the owner (in_person or phone). Same limits as the job page: not on a finished, picked-up "
                          "or closed job, not while it has an invoice, and not on discount lines or lines marked done. "
                          "Declined lines drop out of the totals and the deposit. Logged on the job as recorded by the "
                          "assistant on the owner's word. Nothing is sent to anyone.", _LineApproval,
                          lambda db, key, a: agent_api.set_line_approval(a.job_id, agent_api.LineApprovalIn(
                              line_ids=a.line_ids, decision=a.decision, source=a.source, note=a.note), db, key), False),
    "close_out_job": ("jobs:close", "Only when the owner says a job is done: record the customer's in-person "
                      "or phone approval of the listed lines, mark the work done, and move the job to Complete, or "
                      "Picked up when picked_up is true. Unlisted lines that were never agreed are marked not agreed "
                      "and not billed. No text goes to the customer (no pickup text, no review request) and no "
                      "invoice is made.", _CloseOut,
                      lambda db, key, a: agent_api.close_out(a.job_id, agent_api.CloseOutIn(
                          approved_line_ids=a.approved_line_ids, picked_up=a.picked_up, source=a.source, note=a.note),
                          db, key), False),
    "get_estimate_pdf": ("estimates:read", "A job's estimate as a printable PDF (recommended repair, optional add-ons, "
                         "parts-only tax, 50% deposit, terms), returned as a file, plus the dashboard link that opens "
                         "it for printing. Read only; nothing is sent to anyone.", _Job, _call_estimate_pdf, True),
    "record_deposit": ("payments:write", "Record a deposit a customer already paid on a job (amount, how they paid, "
                       "the day it came in). It shows on the job page and moves onto the invoice when the invoice is "
                       "made. Refuses more than is left on the job, and the same amount, method and day twice without a "
                       "reference. Nothing is sent to anyone.", _Deposit,
                       lambda db, key, a: agent_api.record_deposit(a.job_id, agent_api.DepositIn(
                           amount=a.amount, method=a.method, paid_on=a.paid_on, reference=a.reference), db, key), False),
    "refresh_vehicle_details": ("customers:write", "Fill a vehicle's blank year, model, trim and engine (or a model "
                                "marked to confirm) from its VIN, using NHTSA's free decoder. Never overwrites a filled "
                                "field and skips a VIN whose make doesn't match. The same check runs on its own every 6 "
                                "hours.", _VehicleRef, _call_refresh_vehicle, False),
    "correct_link_opens": ("estimates:write", "Lower a job link's open count (and last-opened time) when a look that "
                           "wasn't the customer's was counted, like a text preview or a staff check. Can only go down. "
                           "Audited. Nothing is sent.", _LinkOpens, _call_correct_opens, False),
    "add_past_work": ("payments:write", "Put work the shop already did and was paid for outside a dashboard job (e.g. a "
                      "QuickBooks payment link) into the vehicle's history: a picked-up job dated the work day, its "
                      "lines agreed and done, and the payment recorded. Refuses another customer's vehicle, a future "
                      "day, more than a year back, or paid above the work. Nothing is sent, invoiced or sent to "
                      "QuickBooks.", _PastWork, _call_past_work, False),
    "list_recent_decisions": ("estimates:read", "Jobs whose estimate lines a customer approved or declined recently "
                              "(approval link or text yes), newest first, with customer, vehicle, the lines and totals. "
                              "Read only; nothing is sent to anyone.", _Decisions,
                              lambda db, key, a: agent_api.recent_decisions(db, a.since, a.include_staff), True),
    "list_website_activity": ("appointments:read", "Bookings, estimate requests and roadside requests that came in from "
                              "the public website, newest first: reference, kind, urgent flag, when it came in, customer, "
                              "vehicle, what they asked for, the visit time for a booking, whether it still needs the owner, "
                              "whether it got the launch offer and whether a confirmation text went out. Read only; nothing "
                              "is sent to anyone.", _WebsiteActivity,
                              lambda db, key, a: website_alerts.recent(db, a.since), True),
    "list_appointments": ("appointments:read", "The appointment calendar.", _Empty,
                          lambda db, key, a: agent_api.list_appointments(db, key), True),
    "book_appointment": ("appointments:write", "Book a tentative appointment for a job (open_job first if there is none), "
                         "within shop hours and without double-booking.",
                         AppointmentInput, lambda db, key, a: agent_api.book_appointment(a, db, key), False),
    "list_board_todos": ("board", "The shop TV to-do list: open to-dos and those ticked off since a time, each with "
                         "its kind (alert from a customer, task from the owner's Tasks page, or manual), its task_key "
                         "and when it was ticked off.", board_agent.BoardList,
                         lambda db, key, a: board_agent.list_todos(db, a), True),
    "add_board_todo": ("board", "Add a to-do to the shop TV. With task_key, adding the same task again returns the "
                       "one already there. It shows on the TV, so no phone numbers or full customer names.",
                       board_agent.BoardAdd, lambda db, key, a: board_agent.add_todo(db, key, a), False),
    "set_board_todo": ("board", "Tick a shop TV to-do off (it moves to Completed) or put it back, by todo_id or task_key. "
                       "Ticking off a customer alert also clears it from Needs attention; alerts can't be put back.",
                       board_agent.BoardSet, lambda db, key, a: board_agent.set_todo(db, key, a), False),
    "ask_owner_question": ("board", "Put a question for the owner in his Questions queue (dashboard Home and the "
                           "Questions page), oldest first, with tap-to-answer buttons. Use it every time you ask him "
                           "something a task waits on, so it can't go stale. Read his answer with "
                           "list_owner_questions. Nothing is sent to anyone.", question_agent.QuestionAsk,
                           lambda db, key, a: question_agent.ask(db, key, a), False),
    "list_owner_questions": ("board", "The owner's Questions queue: questions still waiting on him (oldest first, "
                             "with how long), and answers he gave that you haven't picked up yet. Act on each answer, "
                             "then mark_answer_picked_up. Read only.", question_agent.QuestionList,
                             lambda db, key, a: question_agent.list_questions(db, a), True),
    "mark_answer_picked_up": ("board", "Mark the owner's answer as picked up once you've acted on it, so the "
                              "Questions page shows Claude has it. By question_id or task_key. If he changes his "
                              "answer later it comes back to list_owner_questions.", question_agent.QuestionRef,
                              lambda db, key, a: question_agent.pick_up(db, key, a), False),
    "withdraw_owner_question": ("board", "Take a question off the owner's queue when it no longer holds (it already "
                                "happened, or he answered it somewhere else). By question_id or task_key.",
                                question_agent.QuestionWithdraw,
                                lambda db, key, a: question_agent.withdraw(db, key, a), False),
    "add_suggestion": ("board", "Put an improvement idea on the owner's Suggestions page for him to Approve or "
                       "Pass: a dashboard or website fix, an automation, a cost cut, an iPhone shortcut. Use it every "
                       "time you think of something that would help and isn't already being built, instead of "
                       "leaving it in a chat. One idea per call, specific. An idea already on the list, or one he "
                       "passed on, isn't added again. Nothing is sent to anyone and nothing changes until he "
                       "approves it.", suggestion_agent.SuggestionAdd,
                       lambda db, key, a: suggestion_agent.add(db, key, a), False),
    "list_suggestions": ("board", "The owner's Suggestions list: ideas he approved that are waiting for you to "
                         "build, ones being built, ones still waiting on him, and the titles he passed on (don't "
                         "suggest those again). Read only.", suggestion_agent.SuggestionList,
                         lambda db, key, a: suggestion_agent.list_suggestions(db, a), True),
    "update_suggestion": ("board", "Mark an approved suggestion building (you started it) or built (done; his usual "
                          "okay still decides if it goes live), or withdraw one still waiting on him that no longer "
                          "makes sense. You can't approve or pass one for him.", suggestion_agent.SuggestionUpdate,
                          lambda db, key, a: suggestion_agent.update(db, key, a), False),
    "list_board_timers": ("board", "Countdown timers showing on the shop TV, soonest first, with time left; one that "
                          "ran out shows as time up for a while.", _Empty,
                          lambda db, key, a: board_agent.list_timers(db), True),
    "start_board_timer": ("board", "Start a countdown that shows big on the shop TV and beeps when it runs out, like "
                          "a 5-minute timer or \"Explorer pressure test\" for 15 minutes. Up to "
                          f"{shop_board.TIMER_MAX_RUNNING} at once, {shop_board.TIMER_MAX_MINUTES} minutes at most. "
                          "No phone numbers or full customer names in the label.", board_agent.TimerStart,
                          lambda db, key, a: board_agent.start_timer(db, key, a), False),
    "change_board_timer": ("board", "Stop a shop TV timer (also silences one that ran out) or add five minutes, by "
                           "timer_id or by its label.", board_agent.TimerChange,
                           lambda db, key, a: board_agent.change_timer(db, key, a), False),
    "list_board_jobs": ("board", "Open jobs as the shop TV shows them: first name, vehicle, stage, whether the car is "
                        "marked here at the shop, and hours worked against book time.", _Empty,
                        lambda db, key, a: board_agent.list_jobs(db), True),
    "set_car_here": ("board", "Mark a job's car as at the shop (it shows under Cars here on the TV) or gone. Changes "
                     "only the TV, never the job.", board_agent.CarHere,
                     lambda db, key, a: board_agent.set_here(db, key, a), False),
    "set_job_clock": ("board", "Start or stop the work clock on a job, so the TV shows time worked against book time. "
                      "Starting it on an approved job that hasn't started moves the job to In progress; stopping "
                      "changes only the clock.", board_agent.JobClock,
                      lambda db, key, a: board_agent.set_clock(db, key, a), False),
    "update_job_notes": ("estimates:write", "Add a dated line to a job's tech notes and/or set its concern, as on the "
                         "job page. The tech notes are shop only; for what the customer reads use add_report_item. "
                         "Nothing is sent to anyone.", _JobNotes, _call_job_notes, False),
    "set_job_vehicle": ("estimates:write", "Put a job on another of the same customer's vehicles, when it was "
                        "opened on the wrong one. Open jobs only; adds a dated tech note. Nothing is sent to anyone.",
                        _JobVehicle, _call_job_vehicle, False),
    "file_scan": ("estimates:write", "Put a scan report waiting in Questions for you on a job, as the scan page's job "
                  "box does. Saves the scan's VIN on the job's vehicle if it has none; refuses when the vehicle has a "
                  "different VIN. It shows on the customer's link; nothing is sent to anyone.",
                  _FileScan, _call_file_scan, False),
    "change_appointment": ("appointments:write", "Cancel a visit or mark a confirmed one completed, as the calendar's "
                           "buttons do. Closes the owner's reminder task. Nothing is sent to the customer.",
                           _AppointmentChange, _call_appointment_change, False),
    "send_approval_request": ("estimates:send", "Text the customer their approval link for a job from the shop line, "
                              "the same as the owner pressing Ask for approval on the dashboard, so the text is logged on "
                              "the job. Only when the owner has asked for it to go. If lines changed after the customer answered, "
                              "it texts just the changes (\"we updated your estimate\") and approved lines stay approved. "
                              "Optional message is the text's wording; "
                              "the job's link is added if it isn't in it. Won't send twice: refuses if their link already "
                              "went out (from anywhere) and they haven't replied since, or if texting is paused.",
                              _SendApproval, lambda db, key, a: agent_api.send_approval(
                                  a.job_id, agent_api.SendApprovalIn(offer_snap=a.offer_snap, message=a.message), db, key),
                              False),
    "list_change_decisions": ("changes:read", "The owner's decisions on the Changes page: for each code change "
                              "(GitHub pull request number) whether he approved it or said not now, the exact commit "
                              "he saw, when, and his note. Approved only means approved at that commit; a later "
                              "update needs his yes again. Read only.", _Empty,
                              lambda db, key, a: {"decisions": change_review.decision_list()}, True),
    "get_shop_prices": ("estimates:read", "The shop's labor rates (shop, mobile, diesel, customer-supplied parts, "
                        "mobile service call), the shop supplies rule (on, percent of labor, cap or no cap) and the "
                        "website booking prices, including whether each service shows on the website. Read only.",
                        _Empty, lambda db, key, a: agent_api.get_prices(key), True),
    "update_shop_prices": ("settings:prices", "Change labor rates, the shop supplies rule or website booking prices, "
                           "only when the owner has said exactly what to set. Send only what changes. Everything is "
                           "checked before anything is saved, and each change is kept in Settings history with the old "
                           "value. New labor rates apply to labor added from then on; lines already on estimates keep "
                           "their price. Shop supplies follow the new rule on draft estimates only. The oil change "
                           "special shows on the website once it has a price. Nothing is sent to anyone.", _Prices,
                           lambda db, key, a: agent_api.update_prices(agent_api.PricesIn(**a.model_dump()), db, key), False),
    "confirm_appointment": ("appointments:confirm", "Confirm a tentative appointment, only after the owner has said yes. "
                            "It then shows on his calendar feed and adds his reminder task. Nothing is sent to the customer.",
                            _Appointment, lambda db, key, a: agent_api.confirm_appointment(a.appointment_id, db, key), False),
}


def _tool_list(key) -> list[dict]:
    allowed = set(key.scope_list)
    return [{"name": name, "description": desc, "inputSchema": model.model_json_schema(),
             "annotations": {"readOnlyHint": read_only, "destructiveHint": False}}
            for name, (scope, desc, model, _, read_only) in TOOLS.items() if scope in allowed]


def _text(payload, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(jsonable_encoder(payload), default=str)}], "isError": error}


def _call_tool(db, key, params: dict) -> dict:
    name = params.get("name")
    if name not in TOOLS:
        return _text({"error": f"Unknown tool {name}."}, True)
    scope, _, model, run, _ = TOOLS[name]
    if scope not in key.scope_list:
        return _text({"error": f"This connection is not allowed to {agent_keys.SCOPES[scope].lower()}."}, True)
    try:
        args = model.model_validate(params.get("arguments") or {})
        result = run(db, key, args)
        if isinstance(result, dict) and MCP_CONTENT in result:
            return {"content": result[MCP_CONTENT], "isError": False}
        return _text(result)
    except ValidationError as exc:
        return _text({"error": "Check the details sent.", "problems": json.loads(exc.json(include_url=False))}, True)
    except HTTPException as exc:
        db.rollback()
        return _text({"error": exc.detail, "status": exc.status_code}, True)


def _unauthorized(request: Request, message: str) -> JSONResponse:
    meta = base_url(request) + "/.well-known/oauth-protected-resource"
    return JSONResponse({"error": "invalid_token", "error_description": message}, status_code=401,
                        headers={"WWW-Authenticate": f'Bearer resource_metadata="{meta}"'})


def _rpc(id_, result=None, error=None):
    body = {"jsonrpc": "2.0", "id": id_}
    body["error" if error else "result"] = error or result
    return JSONResponse(body)


@api_router.post("/mcp")
async def mcp(request: Request, db: Session = Depends(get_db)):
    _require_enabled()
    throttle = "agent:" + client_key(request)
    # A valid connection always works; only bad tries are slowed (Claude's addresses are shared).
    key = agent_keys.find(db, agent_api._presented(request.headers.get("authorization"), None))
    if key is None:
        if limiter.locked(throttle):
            return JSONResponse({"error": "Too many failed key attempts. Wait a few minutes."}, status_code=429)
        limiter.record(throttle)
        return _unauthorized(request, "Missing, expired or revoked connection. Reconnect from Claude.")
    try:
        message = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _rpc(None, error={"code": -32700, "message": "Parse error"})
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _rpc(None, error={"code": -32600, "message": "Invalid request"})
    method, id_ = message.get("method"), message.get("id")
    if id_ is None:  # notifications need no answer
        return Response(status_code=202)
    key.last_used_at = agent_keys.utc_now()
    db.commit()
    params = message.get("params") or {}
    if method == "initialize":
        asked = params.get("protocolVersion")
        return _rpc(id_, {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "imperial-operations", "version": "1.0.0"},
                          "instructions": "Imperial Auto Care's shop dashboard. Look a customer up before adding one. "
                                          "Estimates are drafts until staff send them; nothing here contacts customers."})
    if method == "ping":
        return _rpc(id_, {})
    if method == "tools/list":
        return _rpc(id_, {"tools": _tool_list(key)})
    if method == "tools/call":
        return _rpc(id_, _call_tool(db, key, params))
    return _rpc(id_, error={"code": -32601, "message": f"Method not found: {method}"})


@api_router.get("/mcp")
@api_router.delete("/mcp")
def mcp_no_stream():
    return Response(status_code=405, headers={"Allow": "POST"})
