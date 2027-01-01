from typing import List
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from .. import models, ops_core, schemas, auth
from ..database import get_db

router = APIRouter(prefix="/facilities", tags=["facilities"])


class ManagerPass:
    """Stands in for the owner inside one facility only."""

    def __init__(self, facility: models.Facility):
        self.organization_id, self.only_facility = facility.organization_id, facility.id


def get_editor(request: Request, token: str = Depends(auth.oauth2_scheme), db: Session = Depends(get_db)):
    """The owner, or a manager they invited. Use with get_owned_facility."""
    payload = auth.decode_access_token(token) or {}
    if payload.get("kind") != "member":
        return auth.get_current_user(request, token, db)
    actor = ops_core.actor_from_token(token, payload.get("fid"), db)
    ops_core.get_boss(actor, db)
    request.state.who = (actor.fid, None, actor.key, actor.name, actor.role)  # for the record of changes
    return ManagerPass(actor.facility)


def get_owned_facility(facility_id: int, current_user: models.User, db: Session) -> models.Facility:
    """
    THE multi-tenant enforcement point. Fetches a facility only if it
    belongs to the current user's organization. Returns 404 — not 403 —
    for a facility that exists but belongs to someone else, so we never
    even confirm that ID exists in another tenant's data.
    """
    if getattr(current_user, "only_facility", facility_id) != facility_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Facility not found")
    facility = (
        db.query(models.Facility)
        .filter(models.Facility.id == facility_id, models.Facility.organization_id == current_user.organization_id)
        .first()
    )
    if not facility:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Facility not found")
    return facility


@router.post("", response_model=schemas.FacilityOut, status_code=status.HTTP_201_CREATED)
def create_facility(
    payload: schemas.FacilityCreate,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    existing = db.query(models.Facility).filter(models.Facility.slug == payload.slug).first()
    if existing:
        raise HTTPException(status_code=400, detail="That slug is already taken — try another")
    facility = models.Facility(organization_id=current_user.organization_id, **payload.model_dump(exclude_unset=True))
    db.add(facility)
    db.commit()
    db.refresh(facility)
    return facility


@router.get("", response_model=List[schemas.FacilityOut])
def list_my_facilities(
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """Every facility belonging to the caller's organization — never anyone else's."""
    return db.query(models.Facility).filter(models.Facility.organization_id == current_user.organization_id).all()


PRIVATE_KINDS = ("house", "rental")  # somebody's home: its address and phone are not for everyone who guesses a link


def public_view(facility: models.Facility):
    out = schemas.FacilityOut.model_validate(facility)
    if facility.template_type in PRIVATE_KINDS:
        out.address = out.phone = ""
        out.lat = out.lng = None
    return out


@router.get("/{facility_id}", response_model=schemas.FacilityOut)
def get_facility_public(facility_id: int, db: Session = Depends(get_db)):
    """
    Public, unauthenticated — this is what the GUEST-facing find-me app
    calls after a QR scan. No login required to look up a building.
    """
    facility = db.query(models.Facility).filter(models.Facility.id == facility_id).first()
    if not facility:
        raise HTTPException(status_code=404, detail="Facility not found")
    return public_view(facility)


@router.get("/by-slug/{slug}", response_model=schemas.FacilityOut)
def get_facility_by_slug(slug: str, db: Session = Depends(get_db)):
    """Same as above but by slug — what a QR code's URL actually encodes."""
    facility = db.query(models.Facility).filter(models.Facility.slug == slug).first()
    if not facility:
        raise HTTPException(status_code=404, detail="Facility not found")
    return public_view(facility)


@router.put("/{facility_id}", response_model=schemas.FacilityOut)
def update_facility(
    facility_id: int,
    payload: schemas.FacilityUpdate,
    current_user: models.User = Depends(get_editor),
    db: Session = Depends(get_db),
):
    facility = get_owned_facility(facility_id, current_user, db)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(facility, field, value)
    db.commit()
    db.refresh(facility)
    return facility


@router.delete("/{facility_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_facility(
    facility_id: int,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    facility = get_owned_facility(facility_id, current_user, db)
    # Staff point at directory items; Postgres won't drop those while they do.
    db.query(models.StaffMember).filter(models.StaffMember.facility_id == facility.id).update(
        {"dest_directory_item_id": None}
    )
    db.delete(facility)
    db.commit()
    return None
