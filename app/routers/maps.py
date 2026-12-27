"""
The facility map: floor plans, walkways and where everything is. Anyone can
read it; only the owner changes it.
"""
import json

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from .. import auth, models, schemas
from ..database import get_db
from .facilities import get_owned_facility

router = APIRouter(prefix="/facilities/{facility_id}/map", tags=["map"])

MAX_IMAGE = 4 * 1024 * 1024  # the app shrinks plans to well under this


def _image_type(content: bytes) -> str:
    """By its contents, never by what the sender calls it. No SVG: it can run scripts."""
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    raise HTTPException(status_code=400, detail="The plan must be a JPG, PNG or WebP picture")


@router.get("", response_model=schemas.MapOut)
def get_map(facility_id: int, db: Session = Depends(get_db)):
    row = db.query(models.FacilityMap).filter(models.FacilityMap.facility_id == facility_id).first()
    return {"version": row.version, "data": json.loads(row.data)} if row else {}


@router.put("", response_model=schemas.MapOut)
def save_map(
    facility_id: int,
    payload: schemas.MapSave,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    Replaces the map. Refused if someone else saved since it was loaded, so an
    old tab can't wipe out an afternoon of mapping. Anything pointing at a
    level, point or entry that no longer exists is dropped.
    """
    get_owned_facility(facility_id, current_user, db)
    row = (
        db.query(models.FacilityMap)
        .filter(models.FacilityMap.facility_id == facility_id)
        .with_for_update()
        .first()
    )
    if payload.version != (row.version if row else 0):
        raise HTTPException(status_code=409, detail="The map was changed somewhere else. Reload to see the latest.")

    data = payload.data
    images = {i for (i,) in db.query(models.MapImage.id).filter(models.MapImage.facility_id == facility_id)}
    entries = {
        e.id: e for e in db.query(models.DirectoryItem).filter(models.DirectoryItem.facility_id == facility_id)
    }
    levels = {level.id: level for level in data.levels}
    for level in data.levels:
        if level.image not in images:
            level.image = None
    data.points = [p for p in data.points if p.l in levels]
    points = {p.id for p in data.points}
    data.links = [(a, b) for a, b in data.links if a in points and b in points and a != b]
    data.pins = {k: pin for k, pin in data.pins.items() if k in entries and pin.l in levels}

    # Placing something on a level is what says which floor it is on.
    for entry_id, pin in data.pins.items():
        if entries[entry_id].floor != levels[pin.l].name:
            entries[entry_id].floor = levels[pin.l].name

    used = {level.image for level in data.levels if level.image}
    if images - used:
        db.query(models.MapImage).filter(models.MapImage.id.in_(images - used)).delete(synchronize_session=False)

    if not row:
        row = models.FacilityMap(facility_id=facility_id, version=0)
        db.add(row)
    row.version += 1
    row.data = data.model_dump_json()
    db.commit()
    return {"version": row.version, "data": data}


@router.post("/images", response_model=schemas.MapImageOut, status_code=status.HTTP_201_CREATED)
async def add_image(
    facility_id: int,
    request: Request,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """The picture is the request body."""
    get_owned_facility(facility_id, current_user, db)
    content = b""
    async for chunk in request.stream():
        content += chunk
        if len(content) > MAX_IMAGE:
            raise HTTPException(status_code=413, detail="That picture is too large. Use one under 4 MB")
    image = models.MapImage(facility_id=facility_id, mime=_image_type(content), content=content)
    db.add(image)
    db.commit()
    return image


@router.get("/images/{image_id}")
def get_image(facility_id: int, image_id: int, db: Session = Depends(get_db)):
    image = db.query(models.MapImage).filter(
        models.MapImage.id == image_id, models.MapImage.facility_id == facility_id
    ).first()
    if not image:
        raise HTTPException(status_code=404, detail="Picture not found")
    # A changed plan gets a new id, so phones can keep this one.
    return Response(image.content, media_type=image.mime, headers={
        "Cache-Control": "public, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
    })
