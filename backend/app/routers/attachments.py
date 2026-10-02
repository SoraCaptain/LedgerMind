"""Transaction image attachment endpoints.

- POST   /transactions/{tx_id}/attachments   upload 1..3 images (multipart)
- GET    /transactions/{tx_id}/attachments   list a txn's attachments
- GET    /attachments/{id}[?size=thumb]     fetch image bytes (ETag cached)
- DELETE /attachments/{id}                   remove one image

Files live on the local filesystem via services.attachment_storage; clients
only ever see attachment ids — never server paths.
"""

from typing import List

import structlog
from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.database import get_db
from app.models.transaction import Transaction
from app.models.txn_attachment import TxnAttachment
from app.models.user import User
from app.services import attachment_storage

router = APIRouter(tags=["attachments"])
logger = structlog.get_logger()

MAX_ATTACHMENTS = 3
MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # pre-compression cap per file


class AttachmentRead(BaseModel):
    id: int
    txn_id: int
    sort_order: int
    storage_key: str
    orig_filename: str | None = None
    mime: str
    size: int
    width: int | None = None
    height: int | None = None

    model_config = {"from_attributes": True}


def _get_txn(db: Session, tx_id: int, user: User) -> Transaction:
    """Fetch a txn the user owns — 404 for other users' txns."""
    tx = db.get(Transaction, tx_id)
    if not tx or tx.user_id != user.id:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return tx


@router.post("/transactions/{tx_id}/attachments", response_model=List[AttachmentRead], status_code=status.HTTP_201_CREATED)
def add_attachments(tx_id: int, files: List[UploadFile] = File(...), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Attach 1-3 images to a txn (hard cap: 3 per txn overall). Uploads are
    re-compressed server-side (1600px JPEG + 300px thumb); HEIC accepted."""
    tx = _get_txn(db, tx_id, user)
    existing = db.query(TxnAttachment).filter(TxnAttachment.txn_id == tx_id).count()
    if existing + len(files) > MAX_ATTACHMENTS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"每笔交易最多 {MAX_ATTACHMENTS} 张图片（已有 {existing} 张，本次又传了 {len(files)} 张）",
        )

    next_slot = existing + 1
    created: list[TxnAttachment] = []
    stored_keys: list[str] = []  # rolled back if a later file fails validation
    try:
        for f in files:
            if (f.content_type or "").lower() not in attachment_storage.ACCEPTED_MIMES:
                raise HTTPException(
                    status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                    detail=f"不支持的图片类型 {f.content_type}（支持 JPEG/PNG/WebP/HEIC）",
                )
            data = f.file.read(MAX_UPLOAD_BYTES + 1)
            if len(data) > MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=f"单张图片请小于 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB",
                )
            try:
                stored = attachment_storage.store_image(data)
            except Exception:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"文件 {f.filename!r} 无法解码为图片",
                )
            stored_keys.append(stored["key"])
            att = TxnAttachment(
                txn_id=tx_id,
                user_id=tx.user_id,
                sort_order=next_slot,
                storage_key=stored["key"],
                orig_filename=f.filename,
                mime="image/jpeg",  # storage re-encodes everything to JPEG
                size=stored["size"],
                width=stored["width"],
                height=stored["height"],
            )
            db.add(att)
            next_slot += 1
            created.append(att)
    except HTTPException:
        for key in stored_keys:
            attachment_storage.delete_files(key)
        raise

    db.commit()
    for att in created:
        db.refresh(att)
    logger.info("txn_attachments_added", tx_id=tx_id, count=len(created))
    return created


@router.get("/transactions/{tx_id}/attachments", response_model=List[AttachmentRead])
def list_attachments(tx_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _get_txn(db, tx_id, user)
    return (
        db.query(TxnAttachment)
        .filter(TxnAttachment.txn_id == tx_id)
        .order_by(TxnAttachment.sort_order)
        .all()
    )


@router.get("/attachments/key/{storage_key}")
def get_attachment_by_key(storage_key: str, size: str = Query(default="orig"), db: Session = Depends(get_db)):
    """Serve image bytes by unguessable storage key (capability URL).

    Tokenless on purpose: browser <img>/window.open cannot send Authorization
    headers. The key is a server-generated random identifier, unlike the old
    numeric-id endpoint which was enumerable. Mutations (delete) stay
    token-checked."""
    att = (
        db.query(TxnAttachment)
        .filter(TxnAttachment.storage_key == storage_key)
        .first()
    )
    if not att:
        raise HTTPException(status_code=404, detail="Attachment not found")
    thumb = size == "thumb"
    path = attachment_storage.file_path(att.storage_key, thumb=thumb)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Attachment file missing")
    etag = f'"{att.storage_key}{"-t" if thumb else ""}"'
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"ETag": etag, "Cache-Control": "private, max-age=31536000, immutable"},
    )


@router.delete("/attachments/{att_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_attachment(att_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Remove one attachment: DB row first, then best-effort file cleanup.
    Scoped to the owner."""
    att = db.get(TxnAttachment, att_id)
    if not att or att.user_id != user.id:
        raise HTTPException(status_code=404, detail="Attachment not found")
    txn_id, key = att.txn_id, att.storage_key
    db.delete(att)
    db.commit()
    attachment_storage.delete_files(key)
    logger.info("txn_attachment_deleted", attachment_id=att_id, txn_id=txn_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
