from datetime import datetime, timezone
from fastapi import FastAPI, Request, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.middleware.gzip import GZipMiddleware
from app.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy.orm import Session

from app.config import SECRET_KEY
from app.database import get_db, init_db
from app.models import User
from app.auth import hash_password, verify_password, login_user, logout_user, get_current_user, after_login, REMEMBER_DAYS, wants_remember
from app.routes import customers, vehicles, repair_orders, invoices, ai_assist, webhooks, estimate_gen, sign, internal_messaging, alert_center, appointments, my_day, business_settings_page, dispatch, imperial_tasks, dev_work, live, finance, owner_estimates, owner_setup, public_site, staff, messages_page, notifications_page
from app.routes import account_security, local_node, security_center, ro_evidence, agent_api, shop_board
from app.routes import tags as tag_routes
from app.routes import changes as change_routes
from app.routes import owner_questions_page
from app.routes import suggestions_page
from app.routes import developer as developer_routes
from app import dev_section
from app.routes import job_deposit_routes
from app.routes import canned_jobs_page
from app.routes import instant_quote as instant_quote_routes
from app.routes import instant_quote_page
from app.routes import uhaul as uhaul_routes
from app.routes import port_times as port_times_routes
from app.routes import inspection_checklists_page
from app.routes import mail as mail_routes
from app.routes import costs as cost_routes
from app.routes import app_live
from app.routes import tech_link_page
from app import agent_keys, agent_connector, appointment_feed
from app.scheduler import start_board_catch_up, start_idle_alerts, start_mail_sync, start_scheduler, start_vehicle_details

import os
import time

from app.security import limiter
from app.permissions import ROLES, other_shop, role_gate
from app import customer_estimate, invoice_signoff, line_changes
from app import home_summary, legacy_redirects, next_action, preview_check, preview_receipts_check, preview_scans_check, preview_seed, preview_shops_check, public_links
from app import tags as tag_store
from app.public_site import preview_code, preview_open, indexable, visible_lines, hidden_slugs
import hashlib
import html
import re
from urllib.parse import quote
import hmac

app = FastAPI(title="Imperial Auto Care", dependencies=[Depends(role_gate)])
from app import log_redact  # noqa: E402
log_redact.install()  # link codes stay out of the access log

from app import shop_supplies  # noqa: E402

shop_supplies.register()  # keeps the automatic shop supplies line right; off until the owner turns it on

# The cookie may live as long as "Keep me signed in"; each sign-in's own limit
# (Security & Privacy "Sign staff out after", or 30 days when kept) is checked in app.auth.
SESSION_DAYS = REMEMBER_DAYS
from app.tenancy import ShopMiddleware, all_shops as _all_shops
app.add_middleware(ShopMiddleware)  # inside SessionMiddleware: reads the signed-in shop
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, max_age=86400 * SESSION_DAYS, same_site="lax",
                   https_only=bool(os.getenv("RAILWAY_ENVIRONMENT")))

# Compress HTML/CSS/JS. Starlette leaves text/event-stream (live updates) and images alone.
app.add_middleware(GZipMiddleware, minimum_size=1000)

# Static files: a week in the browser for ?v= links, revalidated otherwise (app/static_assets.py)
from app.static_assets import CachedStaticFiles  # noqa: E402

app.mount("/static", CachedStaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")), name="static")

# Templates
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))

# Include routers
app.include_router(customers.router, prefix="/customers", tags=["customers"])
app.include_router(appointments.router, prefix="/appointments", tags=["appointments"])
app.include_router(dispatch.router, prefix="/dispatch", tags=["dispatch"])
app.include_router(dispatch.internal_router, prefix="/internal/dispatch", tags=["internal"])
app.include_router(imperial_tasks.router, prefix="/internal/imperial/tasks", tags=["internal"])
app.include_router(dev_work.router, prefix="/internal/imperial/dev-work", tags=["internal"])
app.include_router(live.router, prefix="/live", tags=["live"])
app.include_router(vehicles.router, prefix="/vehicles", tags=["vehicles"])
app.include_router(local_node.staff_router, prefix="/ro", tags=["local_node"])
app.include_router(ro_evidence.router, prefix="/ro", tags=["repair_orders"])
app.include_router(__import__("app.routes.customer_link", fromlist=["router"]).router, prefix="/ro", tags=["repair_orders"])
app.include_router(__import__("app.routes.job_report", fromlist=["router"]).router, prefix="/ro", tags=["repair_orders"])
app.include_router(job_deposit_routes.router, prefix="/ro", tags=["repair_orders"])
app.include_router(__import__("app.routes.parts_tracking", fromlist=["router"]).router, prefix="/ro", tags=["repair_orders"])
app.include_router(__import__("app.routes.parts_receipts", fromlist=["router"]).router, prefix="/ro", tags=["repair_orders"])
from app.routes import scan_reports as scan_report_routes  # noqa: E402  (scan tool reports by VIN)
app.include_router(scan_report_routes.router, prefix="/ro", tags=["repair_orders"])
app.include_router(scan_report_routes.pages_router, tags=["repair_orders"])
app.include_router(scan_report_routes.public_router, tags=["public"])
app.include_router(canned_jobs_page.router, tags=["repair_orders"])
app.include_router(instant_quote_page.router, tags=["repair_orders"])
app.include_router(inspection_checklists_page.router, tags=["repair_orders"])
app.include_router(repair_orders.router, prefix="/ro", tags=["repair_orders"])
app.include_router(tag_routes.router, prefix="/tags", tags=["tags"])
app.include_router(ro_evidence.public_router, tags=["public"])
# Shop workstation (Imperial Local Node) — its own key, never INTERNAL_API_KEY.
app.include_router(local_node.worker_router, prefix="/internal/local-node", tags=["internal"])
app.include_router(invoices.router, prefix="/invoices", tags=["invoices"])
app.include_router(cost_routes.router, prefix="/finance/costs", tags=["finance"])
app.include_router(owner_estimates.router, prefix="/finance", tags=["finance"])
app.include_router(finance.router, prefix="/finance", tags=["finance"])
app.include_router(mail_routes.router, prefix="/mail", tags=["mail"])
app.include_router(owner_setup.router, tags=["owner_setup"])
app.include_router(account_security.router, tags=["security"])
app.include_router(staff.router, tags=["staff"])
app.include_router(__import__("app.routes.shops_page", fromlist=["router"]).router, tags=["shops"])
app.include_router(__import__("app.routes.shop_signup", fromlist=["router"]).router, tags=["shops"])
app.include_router(business_settings_page.router, tags=["settings"])
app.include_router(appointment_feed.public_router, tags=["calendar_feed"])
app.include_router(appointment_feed.owner_router, tags=["calendar_feed"])
app.include_router(security_center.router, tags=["settings"])
app.include_router(alert_center.router, tags=["alerts"])
app.include_router(my_day.router, tags=["my_day"])
app.include_router(change_routes.router, tags=["changes"])
app.include_router(owner_questions_page.router, tags=["questions"])
app.include_router(suggestions_page.router, tags=["suggestions"])
app.include_router(developer_routes.router, tags=["developer"])
app.include_router(shop_board.router, tags=["shop_board"])
app.include_router(instant_quote_routes.router, tags=["public_site"])
app.include_router(public_site.router, tags=["public_site"])
app.include_router(legacy_redirects.router, tags=["public_site"])
app.include_router(ai_assist.router, prefix="/ai", tags=["ai"])
app.include_router(webhooks.router, prefix="/webhooks", tags=["webhooks"])
app.include_router(uhaul_routes.intake_router, prefix="/webhooks", tags=["webhooks"])
app.include_router(uhaul_routes.router, prefix="/uhaul", tags=["uhaul"])
app.include_router(port_times_routes.hook_router, prefix="/webhooks", tags=["webhooks"])
app.include_router(port_times_routes.router, tags=["port_times"])
app.include_router(estimate_gen.router, prefix="/estimates", tags=["estimates"])
app.include_router(messages_page.router, tags=["messages"])
app.include_router(notifications_page.router, tags=["notifications"])
app.include_router(app_live.router, tags=["app"])  # live pulse and phone alerts (also registers the push hooks)
app.include_router(sign.router, prefix="/sign", tags=["sign"])
app.include_router(tech_link_page.router, tags=["public"])  # a tech's texted job link (/t/...)
# Internal service-to-service API for the standalone messaging module (see
# app/routes/internal_messaging.py) — gated by INTERNAL_API_KEY, not a user
# session, since the caller is another Railway service, not a browser.
app.include_router(internal_messaging.router, prefix="/internal", tags=["internal"])
# Assistant (Claude) API — owner-issued, scoped, revocable keys; never a staff session.
app.include_router(agent_api.router, prefix="/internal/agent/v1", tags=["internal"])
# Claude connector: sign-in (OAuth) and tools (MCP) on top of the same keys. See app/agent_connector.py.
app.include_router(agent_connector.api_router, prefix="/internal/agent", tags=["internal"])
app.include_router(agent_connector.public_router, tags=["internal"])
app.include_router(agent_connector.staff_router, tags=["settings"])


# Recovery startup is intentionally read-only: no schema mutation, default
# account creation, migrations, or customer follow-up scheduler.
from app.recovery import database_audit, read_only_enabled
from app.routes.internal_messaging import internal_key_valid
from fastapi.responses import JSONResponse
import logging
import json

app.state.read_only = read_only_enabled()

READ_ONLY_INTERNAL_WRITES = (
    "/internal/messaging/communications",
    "/internal/dispatch/intake",
    "/internal/dispatch/sync",
    "/internal/dispatch/tick",
    "/internal/dispatch/outbound",
    "/internal/dispatch/draft",
    "/internal/dispatch/handled",
    "/internal/dispatch/owner-action",
)


# Signing in and protecting your own login never touch shop records.
ACCOUNT_WRITES = ("/login", "/login/verify", "/settings/change-password", "/settings/security/start", "/settings/security/confirm", "/settings/security/disable")
# Service-to-service callers and public signature links do not come from a staff page.
CROSS_SITE_ALLOWED = ("/internal/", "/webhooks/")


def cross_site_post(request: Request) -> bool:
    """Browsers label where a form came from. Refuse staff writes started on another site."""
    if request.method in ("GET", "HEAD", "OPTIONS") or request.url.path.startswith(CROSS_SITE_ALLOWED):
        return False
    from app import security_controls
    controls = security_controls.values()
    if not controls["block_cross_site_writes"]:
        return False
    origin = request.headers.get("origin")
    if not origin:
        return controls["require_origin_header"] and not request.headers.get("x-internal-key")
    if origin == "null":
        return True
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    return origin.split("://", 1)[-1] != host


def read_only_exempt(request: Request) -> bool:
    """Writes that stay open during recovery. Keep this list as short as possible.

    The Quo message mirror is exempt only for an authenticated internal caller:
    it appends to the communications log and has no outbound side effects, and
    blocking it silently drops customer conversations from their records.
    Dispatch routes touch only the queue tables, never jobs, invoices or payments.
    """
    if request.url.path in ACCOUNT_WRITES or request.url.path == "/dispatch/sending":
        return True  # the stop switch must work even while read-only
    if request.url.path == "/site/status":
        return True  # looks up a status link and writes nothing
    if request.url.path in ("/settings/business", "/settings/canned-jobs", "/alerts", "/settings/security-privacy"):
        return True  # owner configuration, audited, checks for the owner itself
    if request.url.path.startswith("/settings/users/"):
        return True  # logins only; these routes check for the owner themselves
    if (request.method == "POST" and request.url.path.startswith("/finance/")
            and not request.url.path.startswith("/finance/jobs/")):  # job sourcing records are shop data
        return True  # owner's own money figures only, audited; these routes check for the owner themselves
    if request.method == "POST" and request.url.path.startswith("/changes/"):
        return True  # owner's yes/not now on a code change, kept with history in business_settings; owner-only route
    # The one-time owner claim has its own strong Railway secret + CSRF
    # checks and only updates the sole user credential, not customer data.
    if (request.url.path == "/owner-setup"
            and request.method == "POST"
            and len(os.getenv("IMPERIAL_OWNER_SETUP_TOKEN", "")) >= 32):
        return True
    return (
        request.method == "POST"
        and request.url.path in READ_ONLY_INTERNAL_WRITES
        and internal_key_valid(request.headers.get("x-internal-key"))
    )


PREVIEW_COOKIE = "imperial_preview"
# The phone app's own files hold nothing private, and a phone fetches some of them without cookies.
APP_SHELL_PUBLIC = ("/sw.js", "/offline", "/static/manifest.webmanifest")
PREVIEW_FORM = ('<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>Private preview</title>'
                '<body style="background:#2D0245;color:#fff;font-family:-apple-system,sans-serif;text-align:center;padding:64px 20px"><h1 style="font-size:22px">{title}</h1><p>{help}</p>{error}'
                '<form method="post" action="/preview-access"><input type="hidden" name="next" value="{target}"><input name="code" type="password" aria-label="Access code" autocomplete="off" style="font-size:16px;padding:12px;width:260px;max-width:100%">'
                '<br><button type="submit" style="margin-top:14px;min-height:48px;padding:0 28px;font-size:16px;font-weight:700;background:#EAD272;border:0;border-radius:10px">Continue</button></form>')


def _preview_next(path: str) -> str | None:
    """A page on this preview to land on after the code: a plain local path, never another site."""
    if not path or path in ("/", "/preview-access") or not re.fullmatch(r"/(?![/\\])[A-Za-z0-9/_.\-]{0,200}", path):
        return None
    return path


async def preview_gate(request: Request):
    """Only a disposable preview has a code. Every other deployment skips this."""
    code = preview_code()
    # The outbound workstation authenticates with its dedicated X-Local-Node-Key;
    # it cannot complete the browser-only preview access-code challenge.
    if (not code or request.url.path in ("/healthz", "/readyz") + APP_SHELL_PUBLIC
            or request.url.path.startswith(("/internal/local-node/", "/internal/agent/", "/.well-known/oauth-",
                                             "/webhooks/phone/", "/static/icons/"))):
        return None
    expected = hashlib.sha256(code.encode()).hexdigest()
    if hmac.compare_digest(request.cookies.get(PREVIEW_COOKIE, ""), expected):
        return None
    if request.url.path != "/preview-access":
        path = request.url.path
        gate = f"/preview-access?next={quote(path)}" if request.method == "GET" and _preview_next(path) else "/preview-access"
        return RedirectResponse(gate, status_code=303)

    form = await request.form() if request.method == "POST" else request.query_params
    staff = form.get("next") == "/login"
    asked = _preview_next(str(form.get("next") or ""))  # the page they opened, so a link lands where it points
    target = "/login" if staff else (asked or "/site/")
    page = {
        "title": "Preview staff access" if staff else "Private website preview",
        "help": ("Enter the website preview code first. Then sign in with your preview staff account."
                 if staff else "Enter the preview code to continue."),
        "target": html.escape(target, quote=True),
    }
    if request.method == "POST":
        entered = str(form.get("code", ""))
        if hmac.compare_digest(entered.encode(), code.encode()):
            response = RedirectResponse(target, status_code=303)
            response.set_cookie(PREVIEW_COOKIE, expected, max_age=7 * 86400, httponly=True, secure=True, samesite="lax")
            return response
        return HTMLResponse(PREVIEW_FORM.format(**page, error="<p>That code did not match.</p>"), status_code=403, headers={"X-Robots-Tag": "noindex, nofollow"})
    return HTMLResponse(PREVIEW_FORM.format(**page, error=""), headers={"X-Robots-Tag": "noindex, nofollow"})


@app.middleware("http")
async def app_shell_anchor_redirects(request: Request, call_next):
    """A page loaded in place can't see where a redirect pointed inside the page (#parts, #line-items):
    the browser drops that part. For those, tell the app shell where to go so it lands on the right spot."""
    response = await call_next(request)
    if request.headers.get("hx-boosted") == "true" and response.status_code in (301, 302, 303, 307, 308):
        location = response.headers.get("location", "")
        if "#" in location and location.startswith("/") and not location.startswith("//"):
            go = Response(status_code=200, media_type="text/plain", headers={"X-App-Location": location})
            for cookie in response.headers.getlist("set-cookie"):
                go.headers.append("set-cookie", cookie)
            return go
    return response


@app.middleware("http")
async def recovery_mode(request: Request, call_next):
    gated = await preview_gate(request)
    if gated is not None:
        return gated
    if cross_site_post(request):
        return JSONResponse({"error": "This request came from another site."}, status_code=403)
    if app.state.read_only and request.method not in ("GET", "HEAD", "OPTIONS") and not read_only_exempt(request):
        if "text/html" in request.headers.get("accept", ""):
            return _message_page("Saving is paused", "The system is in read-only mode, so nothing was changed.", 503)
        return JSONResponse({"error": "Recovery audit mode: production changes and external actions are paused.", "read_only": True}, status_code=503)
    response = await call_next(request)
    if preview_code():
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    from app import security_controls
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https" or bool(os.getenv("RAILWAY_ENVIRONMENT"))
    security_controls.apply_headers(response, request.url.path, secure)
    return response

@app.on_event("startup")
def startup():
    from app import shop_board

    shop_board.register_alert_hooks()  # does nothing unless SHOP_BOARD_ALERTS is on
    preview_seed.seed()
    preview_seed.seed_test_shop()
    preview_check.start()
    preview_shops_check.start()
    preview_receipts_check.start()  # does nothing unless PREVIEW_RUN_RECEIPTS_CHECK is on in a preview
    preview_scans_check.start()  # does nothing unless PREVIEW_RUN_SCANS_CHECK is on in a preview
    audit = database_audit()
    app.state.database_audit = audit
    logging.getLogger("uvicorn.error").info("imperial_database_audit %s", json.dumps(audit, sort_keys=True))
    try:  # load the dashboard's own phone-alert key now, so save hooks see it without a database read
        from app import web_push
        logging.getLogger("uvicorn.error").info("phone_alerts %s", web_push.state())
    except Exception:  # noqa: BLE001
        logging.getLogger("uvicorn.error").warning("phone_alerts state check failed")
    # The email check: it only reads Gmail into the inbox.
    if not app.state.read_only and start_mail_sync():
        logging.getLogger("uvicorn.error").info("mail_sync scheduled every 60 seconds")
    # Phone reminders for anything left waiting too long (only does anything once phone alerts are on).
    if not app.state.read_only and os.getenv("IDLE_ALERTS", "on").strip().lower() != "off":
        try:  # a reminder timer that can't start must never stop the dashboard from starting
            if start_idle_alerts():
                logging.getLogger("uvicorn.error").info("idle alerts scheduled")
        except Exception:  # noqa: BLE001
            logging.getLogger("uvicorn.error").warning("idle alerts not scheduled", exc_info=True)
    # Year, model, trim and engine from the VIN where they're blank, every six hours (VEHICLE_DETAILS=off stops it).
    if not app.state.read_only and os.getenv("VEHICLE_DETAILS", "on").strip().lower() != "off":
        try:
            if start_vehicle_details():
                logging.getLogger("uvicorn.error").info("vehicle details from VIN scheduled")
        except Exception:  # noqa: BLE001
            logging.getLogger("uvicorn.error").warning("vehicle details not scheduled", exc_info=True)
    # The TV board's alert catch-up (SHOP_BOARD_ALERTS on): it writes board to-dos, so it runs here, not in a page view.
    if not app.state.read_only and start_board_catch_up():
        logging.getLogger("uvicorn.error").info("board alert catch-up scheduled every %s seconds", shop_board.RECONCILE_EVERY)

def _message_page(title: str, detail: str, status: int) -> HTMLResponse:
    return HTMLResponse('<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">'
                        f'<title>{title}</title><body style="background:#09090b;color:#e4e4e7;font-family:-apple-system,sans-serif;text-align:center;padding:64px 20px">'
                        f'<h1 style="font-size:20px">{title}</h1><p style="color:#a1a1aa">{detail}</p>'
                        '<a href="javascript:history.back()" style="color:#d4a853">Go back</a></body>', status_code=status)


@app.exception_handler(401)
def not_signed_in(request: Request, exc):
    """A person in a browser goes to sign in, then back to the page they wanted."""
    if request.method != "GET" or "text/html" not in request.headers.get("accept", ""):
        return JSONResponse({"detail": exc.detail}, status_code=401)
    path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    request.session["next"] = path[:300]
    return RedirectResponse("/login", status_code=303)


@app.exception_handler(403)
def forbidden(request: Request, exc):
    if "text/html" not in request.headers.get("accept", ""):
        return JSONResponse({"detail": exc.detail}, status_code=403)
    return _message_page("Not available on your login", "Ask the owner if you need access to this.", 403)


@app.exception_handler(404)
def not_found(request: Request, exc):
    if "text/html" not in request.headers.get("accept", ""):
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return HTMLResponse('<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><title>Not found</title>'
                        '<body style="background:#09090b;color:#e4e4e7;font-family:-apple-system,sans-serif;text-align:center;padding:64px 20px">'
                        '<h1 style="font-size:20px">That page could not be found</h1><p style="color:#a1a1aa">It may have moved or been removed.</p>'
                        '<a href="/" style="color:#d4a853">Back to the home page</a></body>', status_code=404)


def _legal_review_titles() -> list[str]:
    from app import security_controls
    return security_controls.pending_review_titles()


_STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    """The phone app's service worker. Served from the root so it can look after every page."""
    with open(os.path.join(_STATIC_DIR, "sw.js"), encoding="utf-8") as f:
        body = f.read()
    return Response(body, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/offline", response_class=HTMLResponse, include_in_schema=False)
def offline_page(request: Request):
    """What the phone app shows when there's no connection. No customer details on it."""
    return templates.TemplateResponse("offline.html", {"request": request})


@app.get("/healthz")
def healthz():
    return {"status": "ok", "mode": "read-only" if app.state.read_only else "active"}

@app.get("/readyz")
def readyz():
    audit = database_audit(include_counts=False)
    ready = audit["connected"] and not audit.get("error_type") and not audit.get("missing_tables") and not audit.get("missing_columns")
    return JSONResponse({"status": "ready" if ready else "not_ready", "database_connected": audit["connected"], "mode": "read-only" if app.state.read_only else "active"}, status_code=200 if ready else 503)


@app.get("/robots.txt", include_in_schema=False)
def robots_txt():
    """Advertise the public sitemap while discouraging crawling of staff paths.

    These directives are not access controls; authentication remains required.
    Customer status links instead use noindex response headers.
    """
    lines = [
        "User-agent: *",
        "Disallow: /internal/",
        "Disallow: /finance/",
        "Disallow: /customers/",
        "Disallow: /vehicles/",
        "Disallow: /ro/",
        "Disallow: /invoices/",
        "Disallow: /settings/",
        "Disallow: /dashboard",
        "Disallow: /login",
    ]
    if indexable():
        lines.append("Sitemap: https://imperialautophx.com/sitemap.xml")
    return Response("\n".join(lines) + "\n", media_type="text/plain",
                    headers={"Cache-Control": "public, max-age=300"})


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml():
    """List only stable public information pages, and only after launch approval."""
    if not indexable():
        return Response(status_code=404, headers={"X-Robots-Tag": "noindex, nofollow"})
    paths = ["/site/", "/site/services", "/site/our-work", "/site/contact", "/site/pricing", "/site/faq"]
    if "rentals" not in hidden_slugs():
        paths.append("/site/rentals")
    paths.extend("/site/services/" + line.slug for line in visible_lines())
    urls = "".join(
        "<url><loc>https://imperialautophx.com" + path + "</loc></url>\n"
        for path in paths
    )
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n' + (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + urls + '</urlset>\n'
    )
    return Response(xml, media_type="application/xml",
                    headers={"Cache-Control": "public, max-age=300"})


@app.get("/", response_class=HTMLResponse)
def root(request: Request):
    if request.session.get("user_id"):
        return RedirectResponse("/dashboard", status_code=302)
    return RedirectResponse("/site/", status_code=302)  # customers land on the website; staff use its login button


def _every_shop():
    """Logins from every shop where shops exist; a plain block where they don't."""
    try:
        from app.tenancy import all_shops
    except ImportError:
        import contextlib
        return contextlib.nullcontext()
    return all_shops()


def _preview_logins(db):
    """Test copy only: the active logins to offer as one-tap buttons."""
    if not preview_open():
        return []
    with _every_shop():
        users = db.query(User).filter(User.is_active.isnot(False)).order_by(User.id).all()
    return [{"id": u.id, "username": u.username, "role": u.role, "shop_id": getattr(u, "shop_id", None) or 1} for u in users]


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(get_db)):
    home = account_security.signed_in_home(request, db)
    if home:  # already signed in (e.g. the code was sent twice): go straight in
        return RedirectResponse(home, status_code=302)
    return templates.TemplateResponse("login.html", {"request": request, "preview_logins": _preview_logins(db)})


@app.post("/preview-signin")
def preview_signin(request: Request, user_id: int = Form(...), db: Session = Depends(get_db)):
    """Test copy only (PREVIEW_OPEN_ACCESS on a preview): sign in as a test login with one tap."""
    if not preview_open():
        raise HTTPException(404)
    with _every_shop():
        user = db.query(User).filter(User.id == user_id).first()
    if not user or user.is_active is False:
        raise HTTPException(404)
    request.session.clear()
    login_user(request, user)
    return RedirectResponse("/my-day" if user.role == "tech" else "/dashboard", status_code=303)


_TIMING_HASH: list[str] = []


def _timing_hash() -> str:
    """A throwaway hash to check against when the username doesn't exist."""
    if not _TIMING_HASH:
        from app.auth import hash_password
        import secrets
        _TIMING_HASH.append(hash_password(secrets.token_urlsafe(16)))
    return _TIMING_HASH[0]


@app.post("/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...), remember: str = Form(""),
                 db: Session = Depends(get_db)):
    keys = (f"user:{username.strip().lower()}", account_security.client_key(request))
    if limiter.locked(*keys):
        return templates.TemplateResponse("login.html", {"request": request, "error": "Too many tries. Wait a few minutes, then try again."}, status_code=429)
    with _all_shops():  # user names are unique across every shop
        user = db.query(User).filter(User.username == username).first()
    # Check a password either way, so a missing username answers no faster than a wrong password.
    password_ok = verify_password(password, user.password_hash if user else _timing_hash())
    from app import tech_links  # a links-only tech gets jobs by text and has no login
    if (password == "imperial2024" or not user or user.is_active is False or not password_ok
            or tech_links.login_refused(db, user)):
        limiter.record(*keys)
        return templates.TemplateResponse("login.html", {"request": request, "error": "Invalid username or password"})
    limiter.clear(*keys)
    if account_security.confirmed_mfa(db, user.id):
        wanted = request.session.get("next")
        request.session.clear()
        request.session["pending_mfa"] = {"user": user.id, "at": time.time(), "remember": wants_remember(remember)}
        if wanted:
            request.session["next"] = wanted  # still go there after the code
        return RedirectResponse("/login/verify", status_code=303)
    login_user(request, user, remember=wants_remember(remember))
    return RedirectResponse(after_login(request, "/my-day" if user.role == "tech" else "/dashboard"), status_code=302)


@app.get("/logout")
def logout(request: Request):
    logout_user(request)
    return RedirectResponse("/login", status_code=302)


def require_tracker_owner(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if user.role != "owner":
        raise HTTPException(403, "The Master Task Tracker is owner-only.")
    imperial_tasks.require_tasks_enabled()
    return user


def tracker_due(value: str):
    from datetime import datetime
    from app.appointments import PHOENIX

    if not value:
        return None
    try:
        due = datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(422, "Enter a valid Phoenix date and time.") from None
    return due.replace(tzinfo=PHOENIX) if due.tzinfo is None else due.astimezone(PHOENIX)


@app.get("/dashboard/tasks", response_class=HTMLResponse)
def master_tasks(request: Request, tab: str = "now", done: bool = False, task: int = 0, scope: str = "jobs",
                 sort: str = "priority",
                 db: Session = Depends(get_db),
                 user: User = Depends(require_tracker_owner)):
    from app import task_board

    tab = "done" if done else (tab if tab in task_board.TABS else "now")
    scope = "review" if scope == "review" else "jobs"
    sort = sort if sort in task_board.SORTS else "priority"
    data = task_board.board(db, linked=scope == "jobs", sort=sort)
    if task:  # a link to one task opens whichever tab holds it
        from app.imperial_task_model import BACKLOG_CATEGORY, PERSONAL_CATEGORY, ImperialTask
        saved = db.get(ImperialTask, task)
        if saved and saved.category in (PERSONAL_CATEGORY, BACKLOG_CATEGORY):
            return RedirectResponse(f"/my-day#todo-{task}", status_code=303)
        for candidate in (scope, "jobs" if scope == "review" else "review"):
            view = data if candidate == scope else task_board.board(db, linked=candidate == "jobs", sort=sort)
            key = next((name for name, cards in view["cards"].items()
                        if any(str(task) in card["ids"].split(",") for card in cards)), None)
            if key:
                tab, scope, data = key, candidate, view
                break
    customer_outreach = []
    if tab == "followup" and scope == "review":
        from datetime import datetime, timezone
        from app import customer_followups
        customer_outreach = customer_followups.board_preview(db, datetime.now(timezone.utc))
    return templates.TemplateResponse("master_tasks.html", {
        "request": request, "user": user, "tab": tab, "cards": data["cards"][tab], "tabs": data["tabs"],
        "done_this_week": data["done_this_week"], "read_only": app.state.read_only,
        "sending_paused": dispatch.is_paused(db), "scope": scope, "sort": sort,
        "sorts": task_board.SORTS, "followup_days": data["followup_days"],
        "customer_outreach": customer_outreach,
    })


@app.post("/dashboard/tasks")
def save_master_task(title: str = Form(...), due: str = Form(""), note: str = Form(""),
                     repair_order_id: int | None = Form(None, ge=1),
                     db: Session = Depends(get_db), user: User = Depends(require_tracker_owner)):
    imperial_tasks.create_dashboard_task(db, user.id, title, tracker_due(due), details=note, repair_order_id=repair_order_id)
    return RedirectResponse("/dashboard/tasks" if repair_order_id else "/dashboard/tasks?scope=review", status_code=303)


@app.post("/my-day/todos")
def save_personal_todo(title: str = Form(...), due: str = Form(""), note: str = Form(""),
                       db: Session = Depends(get_db), user: User = Depends(require_tracker_owner)):
    from app.imperial_task_model import PERSONAL_CATEGORY

    imperial_tasks.create_dashboard_task(db, user.id, title, tracker_due(due), category=PERSONAL_CATEGORY, details=note)
    return RedirectResponse("/my-day#my-to-do", status_code=303)


@app.post("/dashboard/tasks/group")
def update_task_group(ids: str = Form(...), operation: str = Form(...), due: str = Form(""), tab: str = Form("now"),
                      scope: str = Form("jobs"), sort: str = Form("priority"), repair_order_id: int | None = Form(None, ge=1),
                      db: Session = Depends(get_db), user: User = Depends(require_tracker_owner)):
    """One tap acts on every task in a card (all of one customer's stacked Quo updates)."""
    from uuid import uuid4
    from app import task_board

    if operation not in ("complete", "reopen", "wait", "tomorrow", "reschedule", "now", "personal", "defer", "shop"):
        raise HTTPException(422, "Unknown task action.")
    task_ids = [int(part) for part in ids.split(",") if part.strip().isdigit()][:50]
    if not task_ids:
        raise HTTPException(422, "No tasks selected.")
    if operation == "shop" and repair_order_id is None:
        raise HTTPException(422, "Choose an open repair order.")
    when = task_board.tomorrow_morning() if operation == "tomorrow" else tracker_due(due)
    for task_id in task_ids:
        if operation in ("tomorrow", "reschedule"):
            if when is None:
                raise HTTPException(422, "Pick a date and time.")
            steps = [("reopen", None), ("reschedule", when)]
        else:
            steps = [(operation, None)]
        for step, due_at in steps:
            change = imperial_tasks.OwnerTaskChange(messageId=uuid4().hex, operation=step, dueAt=due_at,
                                                   repairOrderId=repair_order_id if step == "shop" else None)
            imperial_tasks.change_task(db, task_id, change, f"owner:{user.id}")
    tab = tab if tab in task_board.TABS else "now"
    scope = "review" if scope == "review" else "jobs"
    sort = sort if sort in task_board.SORTS else "priority"
    if operation == "personal":
        return RedirectResponse("/my-day#my-to-do", status_code=303)
    return RedirectResponse(f"/dashboard/tasks?tab={tab}&scope={scope}&sort={sort}", status_code=303)


@app.post("/dashboard/tasks/{task_id}")
def update_master_task(task_id: int, operation: str = Form(...), due: str = Form(""), next: str = Form(""),
                       db: Session = Depends(get_db), user: User = Depends(require_tracker_owner)):
    from uuid import uuid4

    if operation not in ("complete", "reopen", "reschedule", "wait", "defer", "personal", "shop"):
        raise HTTPException(422, "Unknown task action.")
    change = imperial_tasks.OwnerTaskChange(
        messageId=uuid4().hex, operation=operation, dueAt=tracker_due(due),
    )
    imperial_tasks.change_task(db, task_id, change, f"owner:{user.id}")
    return RedirectResponse(next if next in ("/dashboard", "/my-day#my-to-do") else "/dashboard/tasks", status_code=303)


@app.post("/problems")
def report_problem(request: Request, page: str = Form(""), comment: str = Form(...), db: Session = Depends(get_db)):
    """Any signed-in user can report a problem; it lands on the owner's Fix list."""
    user = get_current_user(request, db)
    imperial_tasks.require_tasks_enabled()
    task = imperial_tasks.create_problem_report(db, user, page, comment)
    if "application/json" in request.headers.get("accept", ""):
        # Sent from the dialog without leaving the page, so a half-filled form keeps its values.
        return JSONResponse({"id": task.id, "status": task.status})
    back = page if page.startswith("/") and not page.startswith("//") and "\\" not in page else "/dashboard"
    sep = "&" if "?" in back else "?"
    return RedirectResponse(f"{back}{sep}reported=1", status_code=303)


@app.get("/problems", response_class=HTMLResponse)
def problem_list(request: Request, fixed: bool = False, db: Session = Depends(get_db),
                 user: User = Depends(require_tracker_owner)):
    from app import dev_section
    dev_section.require(user)
    return templates.TemplateResponse("problems.html", {
        "request": request, "user": user, "fixed": fixed,
        "problems": imperial_tasks.problem_reports(db, include_fixed=fixed),
        "dev_tabs": dev_section.tabs(db, "fixes"),
    })


@app.post("/problems/{task_id}")
def update_problem(task_id: int, operation: str = Form(...), db: Session = Depends(get_db),
                   user: User = Depends(require_tracker_owner)):
    from uuid import uuid4

    if operation not in ("complete", "reopen"):
        raise HTTPException(422, "Unknown action.")
    imperial_tasks.change_task(db, task_id, imperial_tasks.OwnerTaskChange(messageId=uuid4().hex, operation=operation),
                               f"owner:{user.id}")
    return RedirectResponse("/problems", status_code=303)


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, view: str = "", db: Session = Depends(get_db)):
    """Home: one screen in the shop board's style. The full customer queue has its own page."""
    try:
        user = get_current_user(request, db)
    except HTTPException:
        return RedirectResponse("/login", status_code=302)
    if view:  # old links to a queue filter (/dashboard?view=customer) open the full queue
        return RedirectResponse(f"/dashboard/inbox?view={view}", status_code=302)

    from app import open_jobs, shop_board
    from sqlalchemy.exc import SQLAlchemyError
    try:  # the open jobs, once for the whole page (jobs list, flags, next steps, the board's cars)
        jobs = open_jobs.load(db)
    except SQLAlchemyError:
        db.rollback()
        jobs = None
    context = _home_context(request, db, user, "open", jobs=jobs)
    context["board"] = shop_board.snapshot(db, user, jobs=jobs)
    other = other_shop(user)  # another shop: its Home leaves out Imperial's bills goal, U-Haul and questions
    if other:
        context["board"]["show_money"] = False
    if context["board"]["show_money"]:
        from app.routes.finance import home_goal
        context["goal_bar"] = home_goal(db)
        try:  # one "money in today" number on Home: the scoreboard's (payments, deposits, money marked Got it)
            from app.scoreboard import scoreboard
            context["scoreboard"] = scoreboard(db)
        except Exception:  # Home still loads; the strip falls back to the goal bar
            context["scoreboard"] = None
    context["queue_total"] = len(context["dispatch_items"])
    context["dispatch_items"] = context["dispatch_items"][:HOME_QUEUE_ROWS]
    from app import uhaul
    context["uhaul_home"] = None if other else uhaul.home_summary(db)
    context["questions"] = None
    if user.role == "owner" and imperial_tasks.enabled() and not other:  # Claude's questions waiting on him, oldest first
        from app import owner_questions
        context["questions"] = owner_questions.home_card(db)
    return templates.TemplateResponse("dashboard.html", context)


HOME_QUEUE_ROWS = 5  # Home shows the top of the queue; the rest is one tap away


@app.get("/dashboard/inbox", response_class=HTMLResponse)
def dashboard_inbox(request: Request, view: str = "open", reply: int = 0, db: Session = Depends(get_db)):
    """The whole Needs-you queue: every customer text and call waiting on the shop, with filters and rules.
    ?reply=<id> (what a phone alert opens) draws that one customer's reply sheet on top."""
    try:
        user = get_current_user(request, db)
    except HTTPException:
        request.session["next"] = f"/dashboard/inbox?reply={reply}" if reply > 0 else "/dashboard/inbox"
        return RedirectResponse("/login", status_code=302)
    context = _home_context(request, db, user, view)
    context["queue_path"] = "/dashboard/inbox"
    context["queue_back"] = f"/dashboard/inbox?view={context['dispatch_view']}"
    context["sheet"] = dispatch.sheet_context(db, reply, user) if reply > 0 else None
    from app import send_failures
    context["send_failures"] = send_failures.recent(db) if user.role in send_failures.ROLES else []
    return templates.TemplateResponse("inbox.html", context)


@app.post("/dashboard/send-failures/{outbound_id}/handled")
def send_failure_handled(outbound_id: int, request: Request, db: Session = Depends(get_db)):
    """Takes a text that didn't go out off Needs you once someone has dealt with it."""
    from app import send_failures
    user = get_current_user(request, db)
    if user.role not in send_failures.ROLES:
        raise HTTPException(403, "Only the office or the owner can clear this.")
    send_failures.mark_handled(db, outbound_id, user.username)
    return RedirectResponse("/dashboard/inbox#queue", status_code=303)


def _home_jobs(db: Session, all_open: list | None = None) -> tuple[list, dict, dict, int]:
    """Open jobs for Home, one row per customer's vehicle.

    A customer with two open jobs on the same car shows once, as the newest job, with the others linked
    from that row. Cars at the shop come first. Returns (shown jobs, {job id: [other open jobs]},
    {job id: car is here}, number of open jobs). `all_open` is open_jobs.load(db) when the page has it."""
    from sqlalchemy.exc import SQLAlchemyError
    from app import open_jobs, shop_board

    jobs = open_jobs.with_status(open_jobs.load(db) if all_open is None else all_open)
    try:
        marks = shop_board.lot_marks(db)
    except SQLAlchemyError:
        db.rollback()
        marks = {"here": {}, "away": set()}
    newest, others = {}, {}
    for ro in jobs:  # newest first, so the first job seen for a car is the one shown
        key = (ro.customer_id, ro.vehicle_id)
        if key in newest:
            others[newest[key].id].append(ro)
        else:
            newest[key] = ro
            others[ro.id] = []
    here = {ro.id: shop_board.car_here(ro, marks) for ro in newest.values()}
    shown = sorted(newest.values(), key=lambda ro: (not here[ro.id], -ro.id))[:HOME_JOB_ROWS]
    return shown, {ro.id: others[ro.id] for ro in shown}, here, len(jobs)


def _home_context(request: Request, db: Session, user: User, view: str, jobs: list | None = None) -> dict:
    from datetime import datetime
    from app.appointments import PHOENIX
    from app import open_jobs
    if jobs is None:
        jobs = open_jobs.load(db)
    open_ros, job_others, car_here, open_count = _home_jobs(db, jobs)
    from app import job_flags
    home_flags = job_flags.open_jobs_with_flags(db, 8, jobs=jobs)
    queue = dispatch.dashboard_context(db, view)
    for row in queue.get("dispatch_items", []):
        # Days a conversation has waited on the shop; red on Home past LATE_DAYS.
        row["days_waiting"] = 0 if row.get("last_from_us") else next_action.days_since(row["item"].created_at)
    steps = {ro.id: next_action.for_job(db, ro, user.role) for ro in open_ros}
    job_days = {}
    for ro in open_ros:
        step = steps.get(ro.id)
        if step and step["who"] in ("Owner", "Office"):
            job_days[ro.id] = next_action.days_since(next_action.last_activity(ro))
    return {
        "request": request,
        # Saved internal tasks share the attention list. Feature stays off until its migration is verified.
        "imperial_task_snapshot": imperial_tasks.owner_dashboard_tasks(db, user.role),
        "user": user,
        "open_ros": open_ros,
        # Same next step as the Jobs board and job page (one source), not the raw concern text.
        "next_steps": steps,
        "job_tags": tag_store.names_for(db, "job", [ro.id for ro in open_ros]),
        "job_days": job_days,  # days a job has sat on the shop's next step
        "job_others": job_others,  # the customer's other open jobs on the same car, folded into one row
        "car_here": car_here,  # job id: the car is at the shop (the TV board's Here / Not here)
        "home_flags": home_flags,
        "late_days": next_action.LATE_DAYS,
        "can_text": user.role in ("owner", "admin", "office"),
        "open_count": open_count,
        "now": datetime.now(PHOENIX),
        **queue,
        "home": home_summary.summary(db, user),
        "legal_review": _legal_review_titles() if user.role == "owner" else [],
        "read_only": app.state.read_only,
    }


HOME_JOB_ROWS = 8


def _settings(request: Request, db: Session, user: User, **extra):
    query = request.query_params
    return templates.TemplateResponse("settings.html", {
        "request": request, "user": user, "roles": ROLES,
        "users": db.query(User).order_by(User.id).all() if user.role == "owner" else None,
        "user_success": staff.MESSAGES.get(query.get("user_saved")),
        "user_error": (request.session.pop("team_note", None) if query.get("user_error") == "note"
                       else staff.ERRORS.get(query.get("user_error"))),
        "must_change": bool(user.must_change_password), "push_state": _push_state(),
        "multi_shop": __import__("app.tenancy", fromlist=["enabled"]).enabled() and user.role == "owner" and (user.shop_id or 1) == 1,
        "own_shop_setup": __import__("app.tenancy", fromlist=["enabled"]).enabled() and user.role == "owner" and (user.shop_id or 1) != 1,
        **_push_devices(db, user), **_tech_cells(db, user), **_guide_team(db, user),
        **({} if dev_section.enabled() else developer_routes.assistant_keys(db, user, request)),
        "dev_section_on": dev_section.enabled(), "agent_keys_on": agent_keys.enabled(), **_calendar_feed(user),
        **_phone_times(db, user), **extra})


def _guide_team(db: Session, user: User) -> dict:
    """Owner-only: each office login's tips on/off and lessons done, once the staff_guide table exists."""
    if user.role != "owner":
        return {}
    from app import staff_guide
    try:
        if not staff_guide.ready(db):
            return {}
        return {"guide_on": True, "guide_team": staff_guide.team_view(db), "guide_total": len(staff_guide.KEYS)}
    except Exception:
        db.rollback()
        return {}


def _tech_cells(db: Session, user: User) -> dict:
    """Owner-only: techs' cells and companies for the Team card, once the tech_links tables exist."""
    if user.role != "owner":
        return {}
    from app import tech_links
    try:
        if not tech_links.ready(db):
            return {}
        return {"tech_cells_on": True, "tech_contacts": tech_links.contacts(db), "pretty_phone": tech_links.pretty}
    except Exception:
        db.rollback()
        return {}


def _push_state() -> str:
    """Phone alerts card: off (no keys on the server), setup (owner can switch them on), no_table or on."""
    from app import web_push
    try:
        return web_push.state()
    except Exception:
        return "off"


def _push_devices(db: Session, user: User) -> dict:
    """Settings: this login's devices that get phone alerts, and whether their last alerts went through."""
    from app import web_push
    try:
        if web_push.state() != "on":
            return {}
        return {"push_devices": web_push.devices(db, user.id)}
    except Exception:
        db.rollback()
        return {}


def _phone_times(db: Session, user: User) -> dict:
    """Owner-only Settings link to the phone-times setup: a tech's iPhone marks Left shop and Back at shop on
    mobile jobs and U-Haul trips. It's a backup for a forgotten tap, so it sits in Settings."""
    if user.role != "owner":
        return {}
    from app import port_times
    try:
        return {"phone_times_on": port_times.ready(db)}
    except Exception:
        db.rollback()
        return {}


def _calendar_feed(user: User) -> dict:
    """Owner-only Settings card for the private appointment calendar address."""
    if user.role != "owner" or not appointment_feed.enabled():
        return {}
    return {"feed_on": True, "feed_status": appointment_feed.status()}


@app.post("/settings/users/calendar-feed/new", response_class=HTMLResponse)
def new_calendar_feed(request: Request, db: Session = Depends(get_db)):
    owner = appointment_feed._owner(request, db)
    token = appointment_feed.issue(db, owner.username)
    db.commit()
    logging.getLogger("uvicorn.error").info("appointment_feed_issued by_user=%s", owner.id)
    url = appointment_feed.feed_url(request, token)
    # The full address is in this one response only. It is never stored, logged or put in a link elsewhere.
    response = _settings(request, db, owner, feed_new_url=url,
                         feed_webcal_url="webcal://" + url.split("://", 1)[1])
    response.headers.update(PRIVATE_PAGE)
    return response


def _keys_page(request: Request, db: Session, owner: User, **extra):
    """Answer to a key form: the page the keys live on, with the result shown there."""
    if dev_section.enabled():
        return developer_routes.access_page(request, db, owner, **extra)
    return _settings(request, db, owner, **extra)


def _assistant_owner(request: Request, db: Session) -> User:
    user = get_current_user(request, db)
    if user.role != "owner":
        raise HTTPException(403, "Only the owner can manage assistant keys.")
    if not agent_keys.enabled():
        raise HTTPException(404, "Not found")
    return user


@app.post("/settings/users/assistant-keys/create", response_class=HTMLResponse)
async def create_assistant_key(request: Request, db: Session = Depends(get_db)):
    owner = _assistant_owner(request, db)
    form = await request.form()
    try:
        days = int(form.get("days", agent_keys.DEFAULT_EXPIRY_DAYS))
        key, raw = agent_keys.issue(db, owner.id, str(form.get("name", "")), form.getlist("scopes"), days)
    except ValueError as exc:
        return _keys_page(request, db, owner, agent_error=str(exc))
    logging.getLogger("uvicorn.error").info("assistant_key_issued id=%s prefix=%s by_user=%s", key.id, key.key_prefix, owner.id)
    # The plain key is in this one response only. It is never stored, logged or put in a link.
    response = _keys_page(request, db, owner, agent_new_key=raw, agent_new_name=key.name)
    response.headers.update(PRIVATE_PAGE)
    return response


@app.post("/settings/users/assistant-keys/{key_id}/scopes", response_class=HTMLResponse)
async def change_assistant_key_scopes(key_id: int, request: Request, db: Session = Depends(get_db)):
    """Owner ticks or unticks what an active key may do. Takes effect on the key's next request."""
    owner = _assistant_owner(request, db)
    form = await request.form()
    wants_json = "application/json" in request.headers.get("accept", "")  # the boxes save as they're ticked
    try:
        key = agent_keys.set_scopes(db, key_id, form.getlist("scopes"))
    except ValueError as exc:
        if wants_json:
            return JSONResponse({"saved": False, "error": str(exc)}, status_code=400)
        return _keys_page(request, db, owner, agent_error=str(exc))
    if key is None:
        message = "That key is revoked or expired. Create a new one."
        if wants_json:
            return JSONResponse({"saved": False, "error": message}, status_code=409)
        return _keys_page(request, db, owner, agent_error=message)
    logging.getLogger("uvicorn.error").info("assistant_key_scopes_changed id=%s by_user=%s scopes=%s",
                                            key.id, owner.id, key.scopes)
    if wants_json:
        return JSONResponse({"saved": True, "scopes": key.scope_list})
    return RedirectResponse(f"{developer_routes.keys_page()}?agent_saved={key.id}#key-{key.id}", status_code=303)


@app.post("/settings/users/assistant-keys/{key_id}/revoke")
def revoke_assistant_key(key_id: int, request: Request, db: Session = Depends(get_db)):
    owner = _assistant_owner(request, db)
    if agent_keys.revoke(db, key_id, owner.id):
        logging.getLogger("uvicorn.error").info("assistant_key_revoked id=%s by_user=%s", key_id, owner.id)
        return RedirectResponse(f"{developer_routes.keys_page()}?agent_revoked=1#assistant-keys", status_code=303)
    return RedirectResponse(f"{developer_routes.keys_page()}#assistant-keys", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, db: Session = Depends(get_db)):
    try:
        user = get_current_user(request, db)
    except HTTPException:
        return RedirectResponse("/login", status_code=302)
    return _settings(request, db, user)


@app.post("/settings/change-password")
def change_password(
    request: Request,
    db: Session = Depends(get_db),
    current_password: str = Form(...),
    new_password: str = Form(...),
):
    try:
        user = get_current_user(request, db)
    except HTTPException:
        return RedirectResponse("/login", status_code=302)
    if not verify_password(current_password, user.password_hash):
        return _settings(request, db, user, error="Current password is incorrect")
    if not staff.password_ok(new_password):
        return _settings(request, db, user, error=staff.ERRORS["password"])
    user.password_hash, user.must_change_password = hash_password(new_password), False
    db.commit()
    login_user(request, user, remember=request.session.get("remember") is True)  # owner sessions are tied to the password
    return _settings(request, db, user, success="Password updated!")


PRIVATE_PAGE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}


def _status_order(db: Session, token: str):
    from app.models import RepairOrder
    from app.security_controls import link_expired
    # The private link is the access, so it is found whichever shop the job belongs to; the page then runs as that shop.
    with _all_shops():
        ro = db.query(RepairOrder).filter(RepairOrder.public_token == token).first() if token else None
    if not ro or link_expired(ro):
        raise HTTPException(status_code=404, detail="Not found")
    return ro


def _next_visit(db: Session, ro):
    """The job's next booked visit: today's or later. A visit that already passed is history, not a booking
    (found Dec 5: Michaela's page still said "Booked Thu Dec 3, 11:00 AM" two days later)."""
    from app.appointment_model import Appointment
    from app.appointments import PHOENIX
    today = datetime.now(PHOENIX).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return (db.query(Appointment).filter(Appointment.repair_order_id == ro.id, Appointment.status.in_(("confirmed", "tentative")),
                                         Appointment.ends_at >= today)
            .order_by(Appointment.starts_at).first())


def _status_photos(db, ro_id: int) -> dict:
    """The checklist, the photos that sit next to its items, and the job's other photos (PDF reports are listed
    on their own, as customer_docs)."""
    inspection = ro_evidence.inspection_for(db, ro_id)
    photos = [f for f in ro_evidence.attachments_for(db, ro_id, customer_only=True) if not ro_evidence.is_document(f)]
    area_files, shared_files = ro_evidence.photos_by_area(photos, inspection)
    return {"inspection": inspection, "area_files": area_files, "shared_files": shared_files}


def _greeting_name(customer) -> str:
    from app.name_finder import placeholder
    name = (getattr(customer, "first_name", None) or "").strip()
    return "" if not name or placeholder(name) else name


@app.get("/status/{token}", response_class=HTMLResponse)
def public_status(request: Request, token: str, db: Session = Depends(get_db)):
    from app import shop_settings, tenancy
    from app.public_site import business_for
    from app.routes.live import phoenix_label
    ro = _status_order(db, token)
    # A private status URL already authorizes read access. Keep this reference
    # accessible after navigating away in the same signed browser session.
    request.session["site_recent_status"] = {"ref": f"WEB-{ro.id}", "token": ro.public_token}
    from app import customer_links
    from app.routes.repair_orders import require_user
    staff = require_user(request, db) is not None
    with tenancy.use_shop(ro.shop_id):  # the job's own shop: its name, phone, time zone and files
        visit = _next_visit(db, ro)
        # The job page shows when the customer opened it; staff, ?check= links, previews and agents don't count.
        if customer_links.counts_as_open(request, ro.id, staff):
            customer_links.record_open(db, ro.id)
        # Staff see the page as the customer will once the approval text goes out (nothing is saved).
        with customer_links.as_sent(db, ro, on=staff) as previewing:
            return _status_response(request, db, ro, token, visit, staff, previewing)


def _status_response(request, db, ro, token, visit, staff, previewing):
    from app import customer_links, shop_settings, tenancy
    from app.public_site import business_for
    from app.routes.live import phoenix_label
    # The job page's pay and contact details are Imperial's own (Zelle, Apple Pay, phone), so another
    # shop's customers get the plain status page until that shop has its own.
    own_page = ro.shop_id in (None, tenancy.DEFAULT_SHOP_ID) or not tenancy.enabled()
    return templates.TemplateResponse("public_status.html", {
        "request": request, "ro": ro, "reference": f"WEB-{ro.id}", "business": business_for(ro.shop_id),
        "visit": visit, "visit_label": phoenix_label(visit.starts_at, shop_settings.zone(ro.shop_id)) if visit else "",
        "status_url": public_links.public_url(f"/status/{token}"),
        **_status_photos(db, ro.id),
        "customer_docs": ro_evidence.customer_documents(db, ro.id),
        "cl": customer_links.page(db, ro) if own_page else None, "display_name": customer_links.display_name,
        "scan_when": __import__("app.scan_reports", fromlist=["when"]).when,
        # A name still a placeholder ("Unknown") greets as "Hi there" (Dec 8, Lexus job 34).
        "first_name": _greeting_name(ro.customer),
        # A booked visit reads "Booked", not "Request received" (found Dec 4 testing the customer link).
        "status_words": ("Booked" if visit and ro.status == "intake"
                         else customer_links.STATUS_WORDS.get(ro.status, ro.status.replace("_", " ").title())),
        "staff_preview": staff, "as_sent_preview": previewing,
        "estimate": customer_estimate.summary(ro),
        "estimate_updated": line_changes.has_changes(ro),
        "invoice_card": invoice_signoff.status_card(db, ro),
    }, headers=PRIVATE_PAGE)


@app.get("/status/{token}/bill.pdf")
def public_bill_pdf(token: str, db: Session = Depends(get_db)):
    """The customer's estimate, or their invoice once the job is finished, as a PDF. Only when the shop left
    the PDF switch on for this job."""
    from app import customer_links, estimate_pdf, tenancy
    ro = _status_order(db, token)
    if tenancy.enabled() and ro.shop_id not in (None, tenancy.DEFAULT_SHOP_ID):
        raise HTTPException(status_code=404, detail="Not found")  # the PDF letterhead is Imperial's own
    if not customer_links.settings(db, ro.id)["shows"]["pdf"]:
        raise HTTPException(status_code=404, detail="Not found")
    from app import job_report
    bill = customer_links.bill(ro)
    shows = customer_links.settings(db, ro.id)["shows"]
    report = job_report.for_pdf(db, ro) if shows.get("report") else None
    pdf = estimate_pdf.build(ro, kind="invoice" if bill["finished"] else "estimate", bill=bill, report=report)
    name = estimate_pdf.filename(ro)
    if bill["finished"]:
        name = name.replace("Estimate_", "Invoice_", 1)
    return Response(pdf, media_type="application/pdf", headers={
        **PRIVATE_PAGE, "Content-Disposition": f'inline; filename="{name}"', "X-Content-Type-Options": "nosniff"})


@app.get("/status/{token}/visit.ics")
def public_status_calendar(request: Request, token: str, db: Session = Depends(get_db)):
    """Saves the booking, its reference and the status link to the customer's own calendar."""
    import re as _re
    from app import tenancy
    from app.public_site import business_for
    ro = _status_order(db, token)
    with tenancy.use_shop(ro.shop_id):
        visit = _next_visit(db, ro)
    if visit is None:
        raise HTTPException(status_code=404, detail="Not found")
    shop = business_for(ro.shop_id)
    file_name = "imperial" if shop["imperial"] else (_re.sub(r"[^a-z0-9]+", "-", shop["name"].lower()).strip("-")[:40] or "shop")
    from app.routes.live import utc
    stamp = lambda d: utc(d).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    esc = lambda t: str(t).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    link = public_links.public_url(f"/status/{token}")
    street_line = ", ".join(p for p in (shop["street"], shop["city"], " ".join(p for p in (shop["region"], shop["postal"]) if p)) if p)
    where = street_line if visit.location == "shop" else "Mobile visit at your location"
    body = "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:-//{esc(shop['name'])}//Booking//EN", "BEGIN:VEVENT",
        f"UID:visit-{visit.id}@imperialautocare", f"DTSTAMP:{stamp(datetime.now(timezone.utc))}",
        f"DTSTART:{stamp(visit.starts_at)}", f"DTEND:{stamp(visit.ends_at)}",
        f"SUMMARY:{esc(shop['name'] + ' visit, WEB-' + str(ro.id))}",
        f"LOCATION:{esc(where)}",
        f"DESCRIPTION:{esc(f'Reference WEB-{ro.id}. Check status: {link}')}",
        f"URL:{link}", "END:VEVENT", "END:VCALENDAR", ""])
    return Response(body, media_type="text/calendar",
                    headers={**PRIVATE_PAGE, "Content-Disposition": f'attachment; filename="{file_name}-WEB-{ro.id}.ics"'})


