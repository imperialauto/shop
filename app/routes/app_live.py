"""The installed app's live parts: the pulse (server-sent events) and phone alerts (Web Push).

GET  /app/pulse            text/event-stream: {"bell": n, "sig": "..."} whenever it changes (app/live_pulse.py)
GET  /app/push/key         the VAPID public key, or 404 while phone alerts are off
POST /app/push/subscribe   JSON from PushSubscription.toJSON(), saved for the signed-in person
POST /app/push/unsubscribe JSON {"endpoint": ...}
POST /app/push/test        sends a test alert to the signed-in person's own devices
POST /app/push/setup       owner only: the dashboard makes and keeps its own alert signing key (form post)

Signed-in staff only. Writes go through the app's same-origin and read-only checks like every other POST.
The pulse is async and never touches the database on the event loop: each read runs in a worker thread with
its own session, and the request's own session is closed before the stream starts, so an open page holds
no database connection between reads. Each stream ends after MAX_SECONDS; the browser reconnects.
"""
import asyncio
import json
import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import live_pulse, web_push
from app.auth import get_current_user
from app.database import get_db
from app.push_model import PushSubscription

log = logging.getLogger(__name__)
router = APIRouter()

TICK_SECONDS = 5.0
HEARTBEAT_SECONDS = 20.0
MAX_SECONDS = 300.0
RETRY_MS = 5000


def _who(request: Request, db: Session) -> tuple[int, str]:
    try:
        user = get_current_user(request, db)
        return user.id, user.role or ""
    finally:
        db.close()  # the stream must not hold the request's connection for minutes


@router.get("/app/pulse")
async def pulse(request: Request, db: Session = Depends(get_db)):
    user_id, role = await run_in_threadpool(_who, request, db)

    async def stream():
        started = last_beat = time.monotonic()
        last, shop = None, None
        yield f"retry: {RETRY_MS}\n\n"
        while True:
            if await request.is_disconnected():
                return
            try:
                data = await run_in_threadpool(live_pulse.snapshot, user_id, role, shop)
            except Exception:  # noqa: BLE001 - keep the stream; try again next tick
                log.exception("pulse_read_failed")
                data = None
            now = time.monotonic()
            if data is not None:
                shop = data.pop("shop", shop)
                if data != last:
                    last = data
                    last_beat = now
                    yield f"data: {json.dumps(data, separators=(',', ':'))}\n\n"
            if now - last_beat >= HEARTBEAT_SECONDS:
                last_beat = now
                yield ": hb\n\n"
            if now - started >= MAX_SECONDS:
                return
            await asyncio.sleep(TICK_SECONDS)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# ── Phone alerts ────────────────────────────────────────────────────────────

def _user(request: Request, db: Session):
    return get_current_user(request, db)  # 401 when not signed in


def _ready():
    state = web_push.state()
    if state != "on":
        raise HTTPException(404, "Phone alerts are waiting on a database update." if state == "no_table"
                            else "Phone alerts are not switched on.")


async def _json(request: Request) -> dict:
    if "application/json" not in request.headers.get("content-type", ""):
        raise HTTPException(415, "Send JSON.")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "Not valid JSON.")
    if not isinstance(body, dict):
        raise HTTPException(400, "Not valid JSON.")
    return body


@router.get("/app/push/key")
def push_key(request: Request, db: Session = Depends(get_db)):
    _user(request, db)
    if not web_push.enabled():
        raise HTTPException(404, "Phone alerts are not switched on.")
    return JSONResponse({"key": web_push.config().public_b64, "state": web_push.state()},
                        headers={"Cache-Control": "no-store"})


@router.post("/app/push/subscribe")
async def push_subscribe(request: Request, db: Session = Depends(get_db)):
    user = await run_in_threadpool(_user, request, db)
    await run_in_threadpool(_ready)
    body = await _json(request)
    endpoint = body.get("endpoint")
    keys = body.get("keys") if isinstance(body.get("keys"), dict) else {}
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    if not web_push.endpoint_ok(endpoint):
        raise HTTPException(400, "That browser's push service isn't one we send to.")
    if not (isinstance(p256dh, str) and isinstance(auth, str) and web_push.keys_ok(p256dh, auth)):
        raise HTTPException(400, "The browser's keys are missing or wrong.")
    agent = (request.headers.get("user-agent") or "")[:200]
    return await run_in_threadpool(_save_subscription, db, user.id, endpoint, p256dh, auth, agent)


def _save_subscription(db: Session, user_id: int, endpoint: str, p256dh: str, auth: str, agent: str):
    row = db.query(PushSubscription).filter(PushSubscription.endpoint == endpoint).first()
    if row is None:
        row = PushSubscription(user_id=user_id, endpoint=endpoint, p256dh=p256dh, auth=auth, user_agent=agent)
        db.add(row)
    else:  # same device again (or handed to another login on a shared phone): it now belongs to this person
        row.user_id, row.p256dh, row.auth, row.user_agent = user_id, p256dh, auth, agent
        row.disabled_at, row.failed_count = None, 0
    db.flush()
    extra = (db.query(PushSubscription).filter(PushSubscription.user_id == user_id)
             .order_by(PushSubscription.id.desc()).offset(web_push.MAX_DEVICES_PER_USER).all())
    for old in extra:  # oldest devices drop off past the limit
        db.delete(old)
    db.commit()
    log.info("push_subscribed user=%s sub=%s", user_id, row.id)
    return {"ok": True}


@router.post("/app/push/unsubscribe")
async def push_unsubscribe(request: Request, db: Session = Depends(get_db)):
    user = await run_in_threadpool(_user, request, db)
    body = await _json(request)
    endpoint = body.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        raise HTTPException(400, "Missing endpoint.")
    return await run_in_threadpool(_remove_subscription, db, user.id, endpoint)


def _remove_subscription(db: Session, user_id: int, endpoint: str):
    if web_push.state() != "on":
        return {"ok": True, "removed": 0}
    removed = (db.query(PushSubscription)
               .filter(PushSubscription.endpoint == endpoint, PushSubscription.user_id == user_id)
               .delete(synchronize_session=False))
    db.commit()
    return {"ok": True, "removed": removed}


@router.post("/app/push/test")
def push_test(request: Request, db: Session = Depends(get_db)):
    user = _user(request, db)
    _ready()
    counts = web_push.send_test(db, user.id)
    db.commit()
    return counts


@router.post("/app/push/setup")
def push_setup(request: Request, db: Session = Depends(get_db)):
    """The owner's Set Up button: the server makes its own signing key and keeps it. Nothing to copy or paste."""
    user = _user(request, db)
    if (user.role or "") != "owner":
        raise HTTPException(403, "Only the owner can switch phone alerts on.")
    if web_push.state() == "setup":
        web_push.make_server_key(db)
    return RedirectResponse("/settings#phone-alerts", status_code=303)
