"""Inspection follow-up: "Keep an eye on it" and "Needs attention" items come back at the car's next visit.

When a car comes in again (a new job, which is also what a booked appointment opens), the areas an
earlier inspection marked watch or now show on the new job and on its calendar row, so the tech
re-checks them and the office can quote them.

An earlier item drops off by itself when:
- the same area is checked again on a later job for that car (whatever the result), or
- a later job for that car has a line worded the way the inspection's "Add to estimate" words it
  ("Area: ..."), and that line wasn't declined, or
- the office removes it, which writes an audit row. No job, line or inspection row changes.

Read-only apart from that audit row. Nothing here texts anyone.
"""
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.dispatch_model import DispatchAudit
from app.models import RepairOrder, RoInspectionItem

DISMISSED = "inspection_followup_dismissed"
CARRY = ("now", "watch")  # needs attention first
LABELS = {"now": "Needs attention", "watch": "Keep an eye on it"}


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _order(job: RepairOrder) -> tuple:
    return (_utc(job.created_at), job.id)


def _area(text: str | None) -> str:
    return " ".join((text or "").split()).casefold()


def dismissed_ids(db: Session) -> set[int]:
    ids = set()
    for (detail,) in db.query(DispatchAudit.detail).filter(DispatchAudit.action == DISMISSED).all():
        word = (detail or "").split("item ")[-1].split()[:1]
        if word and word[0].isdigit():
            ids.add(int(word[0]))
    return ids


def _on_estimate(area: str, jobs: list[RepairOrder]) -> bool:
    prefix = area + ":"
    for job in jobs:
        for line in job.line_items:
            if line.approval != "declined" and _area(line.description).startswith(prefix):
                return True
    return False


def carried(target: RepairOrder, jobs: list[RepairOrder], items: dict[int, list], gone: set[int]) -> list[dict]:
    """Earlier watch/now items still open for the target job's car. `jobs` are that car's jobs."""
    upto = [j for j in jobs if j.vehicle_id == target.vehicle_id and _order(j) <= _order(target)]
    upto.sort(key=_order)
    newest: dict[str, tuple] = {}
    for job in upto:
        for item in items.get(job.id, []):
            newest[_area(item.area)] = (job, item)  # later jobs overwrite earlier readings
    found = []
    for area, (job, item) in newest.items():
        if job.id == target.id or item.condition not in CARRY or item.id in gone:
            continue
        later = [j for j in upto if _order(j) > _order(job)]
        if _on_estimate(area, later):
            continue
        found.append({"id": item.id, "area": item.area, "condition": item.condition,
                      "label": LABELS[item.condition], "note": item.note or "",
                      "job_id": job.id, "when": _utc(item.created_at or job.created_at),
                      "estimate_text": f"{item.area}: {item.note}" if item.note else item.area})
    found.sort(key=lambda f: (CARRY.index(f["condition"]), -f["when"].timestamp()))
    return found


def _load(db: Session, vehicle_ids: set[int]) -> tuple[list[RepairOrder], dict[int, list]]:
    if not vehicle_ids:
        return [], {}
    jobs = db.query(RepairOrder).filter(RepairOrder.vehicle_id.in_(vehicle_ids)).all()
    items: dict[int, list] = {}
    ids = [j.id for j in jobs]
    if ids:
        rows = db.query(RoInspectionItem).filter(RoInspectionItem.repair_order_id.in_(ids)) \
            .order_by(RoInspectionItem.id).all()
        for row in rows:
            items.setdefault(row.repair_order_id, []).append(row)
    return jobs, items


def for_job(db: Session, ro: RepairOrder) -> list[dict]:
    """Earlier items to re-check on this job. Empty for a closed job."""
    if ro is None or not ro.vehicle_id or ro.status in ("delivered", "cancelled"):
        return []
    jobs, items = _load(db, {ro.vehicle_id})
    if not any(items.get(j.id) for j in jobs if j.id != ro.id):
        return []
    return carried(ro, jobs, items, dismissed_ids(db))


def counts_for(db: Session, orders) -> dict[int, int]:
    """{job id: number of earlier items to re-check}, for calendar rows. One pass for all jobs."""
    orders = [o for o in orders if o is not None and o.vehicle_id and o.status not in ("delivered", "cancelled")]
    jobs, items = _load(db, {o.vehicle_id for o in orders})
    if not items:
        return {}
    gone = dismissed_ids(db)
    counts = {}
    for order in orders:
        n = len(carried(order, jobs, items, gone))
        if n:
            counts[order.id] = n
    return counts


def dismiss(db: Session, item: RoInspectionItem, ro: RepairOrder, actor: str) -> None:
    db.add(DispatchAudit(item_id=None, actor=(actor or "office")[:64], action=DISMISSED,
                         detail=f"job {ro.id} car {ro.vehicle_id} item {item.id}"[:255]))
