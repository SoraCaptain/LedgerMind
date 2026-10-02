"""Users — current-user read/update via Bearer token.

The legacy phone-query upsert (any caller could create/enumerate users) was
removed with the Signal-cli decommission: identity now comes only from the
signed token. Use /auth/register for signup and /ledgers/switch to change
the active ledger.
"""

import structlog
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.database import get_db
from app.models.user import User
from app.schemas.user import UserRead

router = APIRouter(prefix="/users", tags=["users"])
logger = structlog.get_logger()


class UserUpdate(BaseModel):
    name: str | None = None
    base_currency: str | None = None


@router.get("/me", response_model=UserRead)
def get_me(user: User = Depends(get_current_user)):
    """Return the token's user."""
    return user


@router.put("/me", response_model=UserRead)
def update_me(
    payload: UserUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update the current user's profile fields (name / base_currency)."""
    if payload.name is not None:
        user.name = payload.name or None
    if payload.base_currency is not None:
        user.base_currency = payload.base_currency
    db.commit()
    db.refresh(user)
    return user
