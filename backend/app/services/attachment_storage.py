"""Local-filesystem storage for transaction image attachments.

Layout (single dumb directory tree, everything else lives in the DB):

    $ATTACHMENT_DIR/<key[:2]>/<key>.jpg        original (re-compressed)
    $ATTACHMENT_DIR/<key[:2]>/<key>.thumb.jpg  300px thumbnail

``key`` is a uuid4 hex — ASCII-only (no encoding issues when rsyncing to any
filesystem), immutable once written, and carries no business information.
Files are written once and only ever deleted, so incremental rsync of this
one directory is a complete backup.

Uploads are re-encoded (not stored as-is): longest edge capped at 1600px
JPEG q80 — a phone receipt photo drops from 2-4MB to ~150-400KB, which the
Jetson's nearly-full eMMC can actually absorb. The thumbnail serves list /
dialog previews. HEIC is accepted (iOS photos) via pillow-heif when the
package is available.
"""

import io
import logging
import uuid
from pathlib import Path

from PIL import Image, ImageOps

from app.core.config import settings

logger = logging.getLogger(__name__)

MAX_EDGE = 1600
THUMB_EDGE = 300
JPEG_QUALITY = 80
THUMB_QUALITY = 75
# formats Pillow opens for us; HEIC added lazily if pillow-heif is installed
ACCEPTED_MIMES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}

try:  # optional: iOS HEIC support
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:  # pragma: no cover - depends on deployment
    ACCEPTED_MIMES -= {"image/heic", "image/heif"}


def root_dir() -> Path:
    return Path(settings.ATTACHMENT_DIR).expanduser()


def _bucket(key: str) -> Path:
    # shard by first 2 chars so a directory never holds tens of thousands of files
    return root_dir() / key[:2]


def file_path(key: str, thumb: bool = False) -> Path:
    return _bucket(key) / (f"{key}.thumb.jpg" if thumb else f"{key}.jpg")


def store_image(data: bytes) -> dict:
    """Decode, re-encode (original + thumbnail) and persist ``data``.

    Returns ``{key, size, width, height}`` (size/dims of the STORED original,
    not the upload). Raises ``ValueError`` when the bytes are not a decodable
    image.
    """
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)  # honor rotation before re-encoding
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")

    key = uuid.uuid4().hex
    bucket = _bucket(key)
    bucket.mkdir(parents=True, exist_ok=True)

    img.thumbnail((MAX_EDGE, MAX_EDGE))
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
