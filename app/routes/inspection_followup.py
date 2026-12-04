"""Office removes an earlier inspection item from a car's re-check list. See app/inspection_followup.py."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import inspection_followup
from app.database import get_db
from app.models import RepairOrder, RoInspectionItem
from app.routes.repair_orders import require_user

router = APIRouter()


@router.post("/{ro_id}/earlier-inspection/{item_id}/remove")
def remove_earlier_item(request: Request, ro_id: int, item_id: int, db: Session = Depends(get_db)):
    """Takes it off this car's re-check list. The earlier job and its inspection don't change. Texts nobody."""
    user = require_user(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=302)
    if user.role not in ("owner", "admin", "office"):
        raise HTTPException(403, "Only the office can change this.")
    ro = db.get(RepairOrder, ro_id)
    item = db.get(RoInspectionItem, item_id)
    if ro is None or item is None:
        raise HTTPException(404)
    if not any(f["id"] == item.id for f in inspection_followup.for_job(db, ro)):
        raise HTTPException(404, "That item isn't on this car's re-check list.")
    inspection_followup.dismiss(db, item, ro, user.username)
    db.commit()
    return RedirectResponse(f"/ro/{ro_id}?earlier_removed=1#earlier-inspection", status_code=303)
