"""
Updates (events, news) and guides. Both are simple lists on a facility:
anyone can read, only the owner can add or remove.
"""
from typing import List

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from .. import auth, models, schemas
from ..database import get_db
from .facilities import get_owned_facility


def _make_router(name: str, model, create_schema, out_schema) -> APIRouter:
    router = APIRouter(prefix="/facilities/{facility_id}/" + name, tags=[name])

    @router.get("", response_model=List[out_schema])
    def list_entries(facility_id: int, db: Session = Depends(get_db)):
        return db.query(model).filter(model.facility_id == facility_id).order_by(model.id.desc()).all()

    @router.post("", response_model=out_schema, status_code=status.HTTP_201_CREATED)
    def add_entry(
        facility_id: int,
        payload: create_schema,
        current_user: models.User = Depends(auth.get_current_user),
        db: Session = Depends(get_db),
    ):
        get_owned_facility(facility_id, current_user, db)
        entry = model(facility_id=facility_id, **payload.model_dump())
        db.add(entry)
        db.commit()
        db.refresh(entry)
        return entry

    @router.delete("/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
    def remove_entry(
        facility_id: int,
        entry_id: int,
        current_user: models.User = Depends(auth.get_current_user),
        db: Session = Depends(get_db),
    ):
        get_owned_facility(facility_id, current_user, db)
        entry = db.query(model).filter(model.id == entry_id, model.facility_id == facility_id).first()
        if not entry:
            raise HTTPException(status_code=404, detail="Not found")
        db.delete(entry)
        db.commit()

    return router


happenings = _make_router("happenings", models.Happening, schemas.HappeningCreate, schemas.HappeningOut)
guides = _make_router("guides", models.Guide, schemas.GuideCreate, schemas.GuideOut)
