"""Mobile visits: the four taps on a job done at the customer's place, and the text that can go with each.

On the way -> I'm here -> In progress -> Done -> Back at shop. Each tap records the time on the job and, for
the first four, when the owner chooses, texts the customer from the shop line with a short update he can edit
first (signed "- Jae"). Done tells the customer the work is finished so they can come out, pay and look it over.

Port to port: On the way is when he leaves the shop and Back at shop is when he gets back, so the job page
shows travel out, time on site, travel back and the total, for billing. These are the same four times the
U-Haul flow keeps (Leaving now, On site, Work done, Back at shop); UHAUL_STEP maps them so both use one set.

A job counts as mobile when it has a mobile appointment, or when someone turned "Mobile job" on for it on
the job page. The steps live in one business setting (mobile_visits), the same way the TV board keeps which
cars are on the lot, so no new table is needed:
    {"<ro_id>": {"on": true|false|null, "step": "here", "times": {"on_the_way": iso, ...}, "by": "jae"}}
"on" is only set when someone turned it on or off by hand; null means "go by the appointment".

Nothing here sends a text. The route queues it on the owner-approved reply path (app.routes.dispatch).
"""
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import business_settings
from app.appointments import PHOENIX
from app.models import RepairOrder

KEY = "mobile_visits"
ON_THE_WAY, HERE, IN_PROGRESS, DONE, BACK = "on_the_way", "here", "in_progress", "done", "back"
STEPS = (ON_THE_WAY, HERE, IN_PROGRESS, DONE, BACK)
TEXT_STEPS = (ON_THE_WAY, HERE, IN_PROGRESS, DONE)  # Back at shop is for billing; the customer gets no text
# The U-Haul flow's step names for the same moments (its en_route is "Leaving now").
UHAUL_STEP = {"en_route": ON_THE_WAY, "on_site": HERE, "done": DONE, "back": BACK}
# Button words, and how the TV board and job page say where the visit stands.
BUTTONS = {ON_THE_WAY: "On the way", HERE: "I'm here", IN_PROGRESS: "In progress", DONE: "Done",
           BACK: "Back at shop"}
STAGES = {ON_THE_WAY: "On the way", HERE: "On site", IN_PROGRESS: "Working on site", DONE: "Done on site"}
# The job status a step moves the job to, when the job's own rules allow it (app.ro_status_policy).
JOB_STATUS = {IN_PROGRESS: "in_progress", DONE: "complete"}
SIGN_OFF = "- Jae"
MAX_LEN = 600


def _load(db: Session | None = None) -> dict:
    text = None
    if db is not None:
        try:
            row = db.get(business_settings.BusinessSetting, KEY)
            text = row.value if row is not None else None
        except SQLAlchemyError:
            db.rollback()
    if text is None:
        text = business_settings.raw(KEY)
    try:
        data = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return {str(k): v for k, v in data.items() if str(k).isdigit() and isinstance(v, dict)} if isinstance(data, dict) else {}


KEEP_DAYS = 45  # a picked-up job keeps its port-to-port times this long, for billing


def _recent(entry: dict, cutoff: datetime) -> bool:
    for value in (entry.get("times") or {}).values():
        try:
            if datetime.fromisoformat(value) >= cutoff:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _save(db: Session, data: dict, actor: str) -> None:
    rows = dict(db.query(RepairOrder.id, RepairOrder.status).filter(RepairOrder.status != "cancelled"))
    cutoff = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
    kept = {k: v for k, v in sorted(data.items(), key=lambda kv: int(kv[0]))
            if int(k) in rows and (rows[int(k)] != "delivered" or _recent(v, cutoff))}
    if business_settings.save(db, KEY, json.dumps(kept, sort_keys=True), actor[:64]):
        db.flush()
        business_settings.clear_cache()


def has_mobile_visit(db: Session, ro: RepairOrder) -> bool:
    from app.appointment_model import Appointment
    try:
        return db.query(Appointment.id).filter(Appointment.repair_order_id == ro.id,
                                               Appointment.location == "mobile",
                                               Appointment.status != "cancelled").first() is not None
    except SQLAlchemyError:
        db.rollback()
        return False


def state(db: Session, ro: RepairOrder, data: dict | None = None) -> dict:
    """Where this job's mobile visit stands, for the job page and the board."""
    entry = (data if data is not None else _load(db)).get(str(ro.id)) or {}
    manual = entry.get("on")
    mobile = manual if isinstance(manual, bool) else has_mobile_visit(db, ro)
    step = entry.get("step") if entry.get("step") in STEPS else None
    times = {}
    for key, value in (entry.get("times") or {}).items():
        try:
            times[key] = datetime.fromisoformat(value).astimezone(PHOENIX)
        except (TypeError, ValueError):
            continue
    nxt = STEPS[STEPS.index(step) + 1] if step and step != BACK else (None if step == BACK else ON_THE_WAY)
    return {"mobile": bool(mobile), "manual": isinstance(manual, bool), "step": step,
            "stage": STAGES.get(step) or ("Back at shop" if step == BACK else None), "next": nxt, "times": times,
            "port": port_to_port(times)}


def _minutes(start, end) -> int | None:
    if start is None or end is None or end < start:
        return None
    return int((end - start).total_seconds() // 60)


def port_to_port(times: dict) -> dict:
    """Minutes out, on site, back and in total, from the times on the job. A leg with a missing end is None."""
    out = _minutes(times.get(ON_THE_WAY), times.get(HERE))
    on_site = _minutes(times.get(HERE), times.get(DONE))
    back = _minutes(times.get(DONE), times.get(BACK))
    total = _minutes(times.get(ON_THE_WAY), times.get(BACK))
    return {"out": out, "on_site": on_site, "back": back, "total": total,
            "travel": (out + back) if out is not None and back is not None else None}


def undo(db: Session, ro: RepairOrder, actor: str) -> str | None:
    """Clears the latest tap (a wrong time would bill wrong). Returns the step cleared, or None."""
    data = _load(db)
    entry = data.get(str(ro.id)) or {}
    times = entry.get("times") or {}
    done = [s for s in STEPS if s in times]
    if not done:
        return None
    last = done[-1]
    times.pop(last, None)
    entry["step"] = done[-2] if len(done) > 1 else None
    entry["by"] = actor[:64]
    _save(db, data, actor)
    return last


def set_mobile(db: Session, ro: RepairOrder, on: bool, actor: str) -> None:
    data = _load(db)
    entry = data.setdefault(str(ro.id), {})
    entry["on"] = bool(on)
    _save(db, data, actor)


def record(db: Session, ro: RepairOrder, step: str, actor: str, now: datetime | None = None) -> None:
    """Marks the visit at this step. Tapping a step again keeps the first time it was reached."""
    if step not in STEPS:
        raise ValueError("Unknown step.")
    data = _load(db)
    entry = data.setdefault(str(ro.id), {})
    entry["step"] = step
    entry["by"] = actor[:64]
    times = entry.setdefault("times", {})
    times.setdefault(step, (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds"))
    _save(db, data, actor)


def board_stage(db: Session, ro: RepairOrder, data: dict | None = None) -> str | None:
    """The TV board's word for a mobile job on the move, or None to use the job's own stage."""
    entry = (data if data is not None else _load(db)).get(str(ro.id)) or {}
    if entry.get("on") is False:
        return None
    return STAGES.get(entry.get("step"))


def all_visits(db: Session) -> dict:
    return _load(db)


def _first_name(ro: RepairOrder) -> str | None:
    from app.approval_links import greeting_for
    name = greeting_for(ro) if ro.customer else "there"
    return None if not name or name == "there" else name


def _car(ro: RepairOrder) -> str:
    v = ro.vehicle
    car = " ".join(str(x) for x in (v.year, v.make, v.model) if x) if v else ""
    return car or "vehicle"


def default_text(ro: RepairOrder, step: str, minutes: int | None = None) -> str:
    """The update the customer gets for a step, ready for the owner to edit. Says nothing about prices."""
    name = _first_name(ro)
    hi = f"Hi {name}, " if name else "Hi, "
    car = _car(ro)
    if step == ON_THE_WAY:
        eta = f" and should be there in about {minutes} minutes" if minutes else ""
        body = f"{hi}this is Jae with Imperial Auto Care. I'm on my way to you now{eta}."
    elif step == HERE:
        body = f"{hi}I'm here. I'll get set up and start on your {car}. No need to come out yet."
    elif step == IN_PROGRESS:
        body = f"{hi}I'm working on your {car} now. I'll let you know as soon as it's done."
    elif step == DONE:
        body = (f"{hi}I'm all done with your {car}. Whenever you're ready, come on out and I'll show you what I did "
                f"and we can take care of payment.")
    elif step == BACK:
        return ""  # nothing is texted when he gets back to the shop
    else:
        raise ValueError("Unknown step.")
    return f"{body}\n{SIGN_OFF}"
