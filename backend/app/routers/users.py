"""Users — current-user read/update via Bearer token.

The legacy phone-query upsert (any caller could create/enumerate users) was
removed with the Signal-cli decommission: identity now comes only from the
signed token. Use /auth/register for signup and /ledgers/switch to change
the active ledger.
"""

import io

import structlog
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from PIL import Image
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.database import get_db
from app.models.user import User
from app.routers.upload import _content_digest, store_file
from app.schemas.user import UserRead
from app.services.attachment_storage import normalize_image

router = APIRouter(prefix="/users", tags=["users"])
logger = structlog.get_logger()


class UserUpdate(BaseModel):
    # max_length mirrors users.name varchar(100) — without it a long name
    # hit the DB and surfaced as a 500 instead of 422
    name: str | None = Field(default=None, max_length=100)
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


# Avatars render at ≤64px (w-16 in the dialog); 300px covers retina zooms.
AVATAR_EDGE = 300
AVATAR_MAX_BYTES = 20 * 1024 * 1024


@router.post("/me/avatar", response_model=UserRead)
async def upload_avatar(
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Set the caller's avatar: normalize → 300px JPEG stored content-addressed
    in the shared upload dir, served by GET /upload/{filename}."""
    content = await file.read()
    if len(content) > AVATAR_MAX_BYTES:
        raise HTTPException(status_code=413, detail="文件太大（上限 20MB）")
    try:
        img = normalize_image(Image.open(io.BytesIO(content)))
        img.load()  # PIL decodes lazily — force it here so a truncated file 422s, not 500s
    except Exception:
        raise HTTPException(status_code=422, detail=f"文件 {file.filename!r} 无法解码为图片")
    img.thumbnail((AVATAR_EDGE, AVATAR_EDGE))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    data = buf.getvalue()
    name = f"{_content_digest(data)}.jpeg"
    store_file(data, name)
    user.avatar = f"/api/v1/upload/{name}"
    db.commit()
    db.refresh(user)
    return user
