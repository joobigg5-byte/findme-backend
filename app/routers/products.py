"""
Goods sold by the shops in a facility. Anyone can read; only the owner writes.
"""
from typing import List

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from .. import auth, models, schemas
from ..database import get_db
from .facilities import get_owned_facility

router = APIRouter(prefix="/facilities/{facility_id}/products", tags=["products"])

# Visitors download the whole list so search is instant; this keeps it small.
MAX_PRODUCTS = 20000


def _check_shops(facility_id: int, shop_ids: set, db: Session):
    """Goods may only point at shops in the same facility."""
    found = db.query(models.DirectoryItem.id).filter(models.DirectoryItem.facility_id == facility_id)
    if shop_ids - {row[0] for row in found}:
        raise HTTPException(status_code=400, detail="That shop is not in this facility")


def _get_product(facility_id: int, product_id: int, db: Session) -> models.Product:
    product = db.query(models.Product).filter(
        models.Product.id == product_id, models.Product.facility_id == facility_id
    ).first()
    if not product:
        raise HTTPException(status_code=404, detail="Item not found")
    return product


@router.get("", response_model=List[schemas.ProductOut])
def list_products(facility_id: int, db: Session = Depends(get_db)):
    return db.query(models.Product).filter(models.Product.facility_id == facility_id).order_by(models.Product.id).all()


@router.post("/bulk", response_model=schemas.ProductBulkResult)
def save_products(
    facility_id: int,
    payload: schemas.ProductBulk,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    Adds goods, or updates the ones a shop already lists under the same name,
    so uploading the same sheet again refreshes prices and stock. All or nothing.
    """
    get_owned_facility(facility_id, current_user, db)
    _check_shops(facility_id, {i.directory_item_id for i in payload.items}, db)
    known = {
        (p.directory_item_id, p.name.strip().lower()): p
        for p in db.query(models.Product).filter(models.Product.facility_id == facility_id)
    }
    before = len(known)
    updated = set()
    for item in payload.items:
        key = (item.directory_item_id, item.name.strip().lower())
        product = known.get(key)
        if product is None:
            product = known[key] = models.Product(facility_id=facility_id)
            db.add(product)
        elif product.id:
            updated.add(product.id)
        for field, value in item.model_dump().items():
            setattr(product, field, value)
    if len(known) > MAX_PRODUCTS:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"A facility can list up to {MAX_PRODUCTS:,} items")
    db.commit()
    return schemas.ProductBulkResult(added=len(known) - before, updated=len(updated))


@router.put("/{product_id}", response_model=schemas.ProductOut)
def update_product(
    facility_id: int,
    product_id: int,
    payload: schemas.ProductUpdate,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    get_owned_facility(facility_id, current_user, db)
    product = _get_product(facility_id, product_id, db)
    changes = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if "directory_item_id" in changes:
        _check_shops(facility_id, {changes["directory_item_id"]}, db)
    for field, value in changes.items():
        setattr(product, field, value)
    db.commit()
    db.refresh(product)
    return product


@router.delete("/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_product(
    facility_id: int,
    product_id: int,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    get_owned_facility(facility_id, current_user, db)
    db.delete(_get_product(facility_id, product_id, db))
    db.commit()
