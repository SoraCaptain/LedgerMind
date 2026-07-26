"""Users — upsert via Signal sender phone, read current user info."""

import structlog
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.user import User
from app.schemas.user import UserCreate, UserRead

router = APIRouter(prefix="/users", tags=["users"])
logger = structlog.get_logger()


@router.get("/me", response_model=UserRead)
def get_or_create_user(
    phone: str = Query(...),
    name: str = Query(""),
    db: Session = Depends(get_db),
):
    """Get user by phone; upsert if not exists (Signal sender first contact)."""
    user = db.query(User).filter(User.phone == phone).first()
    if not user:
        user = User(phone=phone, name=name or None)
        db.add(user)
        db.commit()
        db.refresh(user)
        logger.info("user_created", user_id=user.id, phone=phone)
    return user


@router.put("/me", response_model=UserRead)
def update_user(
    phone: str = Query(...),
    name: str | None = Query(None),
    base_currency: str | None = Query(None),
    last_ledger_id: int | None = Query(None),
    db: Session = Depends(get_db),
):
    """Update user profile fields."""
    user = db.query(User).filter(User.phone == phone).first()
    if not user:
        return get_or_create_user(phone=phone, name=name or "", db=db)
    if name is not None:
        user.name = name or None
    if base_currency is not None:
        user.base_currency = base_currency
    if last_ledger_id is not None:
        user.last_ledger_id = last_ledger_id
    db.commit()
    db.refresh(user)
    return user
