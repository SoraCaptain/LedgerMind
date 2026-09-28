"""Local-filesystem storage for transaction image attachments.

Layout (single dumb directory tree, everything else lives in the DB):

    $ATTACHMENT_DIR/<key[:2]>/<key>.jpg        original (re-compressed)
    $ATTACHMENT_DIR/<key[:2]>/<key>.thumb.jpg  300px thumbnail

``key`` is a uuid4 hex — ASCII-only (no encoding issues when rsyncing to any
filesystem), immutable once written, and carries no business information.
Files are written once and only ever deleted, so incremental rsync of this
one directory is a complete backup.

Uploads are re-encoded (not stored as-is): shortest edge normalized to
1024px (aspect kept, down-only) JPEG q80 — the normalized image is THE
stored original; everything downstream (thumbnails, display, OCR) works off
it and the raw upload is discarded. The thumbnail serves list / dialog
previews. HEIC is accepted (iOS photos) via pillow-heif when the package is
available.
"""

import io
import logging
import uuid
from pathlib import Path

from PIL import Image, ImageOps

from app.core.config import settings

logger = logging.getLogger(__name__)

THUMB_EDGE = 300
THUMB_EDGE = 300
JPEG_QUALITY = 80
THUMB_QUALITY = 75
# Uploads are normalized to this SHORTEST edge (aspect kept, down-only —
# smaller images pass through untouched). The normalized image IS the stored
# original: thumbnails, display and OCR all work off it; the raw upload is
# discarded. 1024px shortest edge is plenty for receipts/OCR and keeps the
# eMMC and the tailscale/phone path comfortable.
MIN_EDGE = 1024
# formats Pillow opens for us; HEIC added lazily if pillow-heif is installed
ACCEPTED_MIMES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}

try:  # optional: iOS HEIC support
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:  # pragma: no cover - depends on deployment
    ACCEPTED_MIMES -= {"image/heic", "image/heif"}


def normalize_image(img: Image.Image) -> Image.Image:
    """EXIF-orient, flatten to RGB, and cap the SHORTEST edge at MIN_EDGE
    (aspect preserved). Images already within the cap pass through unchanged
    (never upscaled). Shared by txn attachments and the chat upload path."""
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    short = min(img.width, img.height)
    if short > MIN_EDGE:
        scale = MIN_EDGE / short
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    return img


def root_dir() -> Path:
    return Path(settings.ATTACHMENT_DIR).expanduser()


def _bucket(key: str) -> Path:
    # shard by first 2 chars so a directory never holds tens of thousands of files
    return root_dir() / key[:2]


def file_path(key: str, thumb: bool = False) -> Path:
    return _bucket(key) / (f"{key}.thumb.jpg" if thumb else f"{key}.jpg")


def store_image(data: bytes) -> dict:
    """Decode, normalize (shortest edge ≤1024) + thumbnail and persist ``data``.

    Returns ``{key, size, width, height}`` (size/dims of the STORED original,
    not the upload). Raises ``ValueError`` when the bytes are not a decodable
    image.
    """
    img = normalize_image(Image.open(io.BytesIO(data)))

    key = uuid.uuid4().hex
    bucket = _bucket(key)
    bucket.mkdir(parents=True, exist_ok=True)

    img.save(file_path(key), "JPEG", quality=JPEG_QUALITY)

    thumb = img.copy()
    thumb.thumbnail((THUMB_EDGE, THUMB_EDGE))
    thumb.save(file_path(key, thumb=True), "JPEG", quality=THUMB_QUALITY)

    return {"key": key, "size": file_path(key).stat().st_size,
            "width": img.width, "height": img.height}


def delete_files(key: str) -> None:
    """Best-effort removal of both variants; missing files are not an error."""
    for path in (file_path(key), file_path(key, thumb=True)):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:  # pragma: no cover - fs-level failure
            logger.warning("attachment_file_delete_failed", extra={"path": str(path), "error": str(exc)})
    # drop the bucket dir too when the pair was its only content
    try:
        _bucket(key).rmdir()
    except OSError:
        pass  # not empty / already gone — fine


def bind_image_to_txn(db, txn_id: int, user_id: int | None, image_path: str) -> bool:
    """Attach a server-side image file (e.g. a chat receipt upload) to a txn
    as its first attachment. Best-effort: never raises — recording must not
    fail because of the image. Used by BOTH record paths (the receipt node
    and the plain record node, whose intent the HITL resume may re-route to).
    """
    if not image_path or not Path(image_path).is_file():
        return False
    try:
        with open(image_path, "rb") as f:
            stored = store_image(f.read())
        from app.models.txn_attachment import TxnAttachment

        db.add(TxnAttachment(
            txn_id=txn_id,
            user_id=user_id,
            sort_order=1,
            storage_key=stored["key"],
            orig_filename=Path(image_path).name,
            mime="image/jpeg",  # uploads are normalized to JPEG
            size=stored["size"],
            width=stored["width"],
            height=stored["height"],
        ))
        db.commit()
        return True
    except Exception as exc:
        logger.warning("receipt_image_bind_failed", extra={"txn_id": txn_id, "error": str(exc)})
        return False
