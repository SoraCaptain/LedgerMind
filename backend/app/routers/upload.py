"""Chat file upload. Images are normalized (shortest edge 1024) into a
stored display variant + a 300px thumbnail, served for chat display and
handed to the agent for OCR — the raw image bytes are discarded. Documents
(bank statement PDFs, CSV/Excel ledger exports) store as-is, no variants.

Why image normalization: uploads are iPhone photos (2-4MB). Serving the raw bytes as
a chat thumbnail fails outright on tailscale/phone paths (frame renders, image
never loads) and wastes disk. Stored variants (filenames are the sha256
of the stored bytes — identical re-uploads reuse the existing file; the
new chat message just references the same URL, and the file dies with
its last referencing message):
  <sha256>.jpeg        normalized original, shortest edge ≤1024 (~150-250KB)
  <sha256>.thumb.jpeg  300px thumbnail (~10-20KB) — chat bubble src
Documents (PDF/CSV/Excel) are stored as-is under their content hash too.
Legacy uuid-named files are still served as-is when no variant exists.
"""

import hashlib
import io
import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from fastapi.responses import FileResponse
from PIL import Image
from pydantic import BaseModel

from app.core.config import settings
from app.core.deps import get_current_user
from app.models.user import User
from app.services.attachment_storage import normalize_image

router = APIRouter(prefix="/upload", tags=["upload"])


def _resolve_upload_dir() -> str:
    """Storage dir for chat uploads.

    settings.UPLOAD_DIR (cloud: the /data/uploads bind mount) when set;
    otherwise the legacy in-repo backend/uploads — the Jetson layout this
    module was born with. Regression: the env var was plumbed through
    config/compose/.env but never read here, so the cloud served 404s for
    every migrated image while the files sat unread in the bind mount.
    """
    configured = (settings.UPLOAD_DIR or "").strip()
    if configured:
        return str(Path(configured).expanduser())
    return os.path.join(os.path.dirname(__file__), "..", "..", "uploads")


UPLOAD_DIR = _resolve_upload_dir()
os.makedirs(UPLOAD_DIR, exist_ok=True)

THUMB_EDGE = 300

# Non-image documents — bank statement PDFs and CSV/Excel ledger/bill
# exports — store as-is: no normalization, no thumbnail.
DOC_MAX_BYTES = 20 * 1024 * 1024

# Binary formats must carry the right magic; CSV has none (plain text —
# the import parser owns its content validation).
_DOC_MAGIC = {
    ".pdf": (b"%PDF", "PDF"),
    ".xlsx": (b"PK\x03\x04", "Excel (xlsx)"),
    ".xls": (b"\xd0\xcf\x11\xe0", "Excel (xls)"),
}
_EXT_BY_MIME = {
    "application/pdf": ".pdf",
    "text/csv": ".csv",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-excel": ".xls",
}

_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
    ".csv": "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
}


class UploadResponse(BaseModel):
    path: str       # absolute SERVER path — feeds the agent's OCR (image_path)
    filename: str
    url: str        # browser-accessible URL for chat display


def _content_digest(data: bytes) -> str:
    """sha256 of the bytes as stored — content-addressed names make an
    identical re-upload reuse the file instead of piling up copies."""
    return hashlib.sha256(data).hexdigest()


def store_file(data: bytes, name: str) -> str:
    """Content-addressed write into UPLOAD_DIR — identical bytes are a no-op.
    Shared with the users router (avatar uploads)."""
    path = os.path.join(UPLOAD_DIR, name)
    if not os.path.isfile(path):
        with open(path, "wb") as f:
            f.write(data)
    return path


# Both paths must answer directly: a no-slash POST otherwise gets FastAPI's
# 307 redirect whose Location (absolute, behind the tailscale/vite proxy)
# points at localhost:8008 — phone browsers follow it and fail ("Load failed").
@router.post("", response_model=UploadResponse)
@router.post("/", response_model=UploadResponse)
async def upload_image(file: UploadFile = File(...), user: User = Depends(get_current_user)):
    content = await file.read()

    ext = os.path.splitext(file.filename or "")[1].lower()
    mime = (file.content_type or "").lower()
    if not ext:
        ext = _EXT_BY_MIME.get(mime, "")   # some browsers send MIME only
    is_doc = ext in _DOC_MAGIC or ext == ".csv"
    if is_doc:
        magic_label = _DOC_MAGIC.get(ext)
        if magic_label and not content.startswith(magic_label[0]):
            raise HTTPException(status_code=422, detail=f"文件内容不是有效的 {magic_label[1]}")
        if len(content) > DOC_MAX_BYTES:
            raise HTTPException(status_code=413, detail="文件太大（上限 20MB）")
        name = f"{_content_digest(content)}{ext}"
        path = store_file(content, name)
        return UploadResponse(
            path=os.path.abspath(path),
            filename=name,
            url=f"/api/v1/upload/{name}",
        )

    try:
        img = normalize_image(Image.open(io.BytesIO(content)))
    except Exception:
        raise HTTPException(status_code=422, detail=f"文件 {file.filename!r} 无法解码为图片")

    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    display = buf.getvalue()
    base = _content_digest(display)
    display_path = store_file(display, f"{base}.jpeg")
    thumb_path = os.path.join(UPLOAD_DIR, f"{base}.thumb.jpeg")
    if not os.path.isfile(thumb_path):
        thumb = img.copy()
        thumb.thumbnail((THUMB_EDGE, THUMB_EDGE))
        thumb.save(thumb_path, "JPEG", quality=75)

    return UploadResponse(
        path=os.path.abspath(display_path),
        filename=f"{base}.jpeg",
        url=f"/api/v1/upload/{base}.jpeg",
    )


@router.get("/{filename}")
def get_uploaded_image(filename: str, size: str = Query(default="display"), download: int = Query(default=0)):
    """Serve an uploaded image (chat thumbnails/viewer).

    size=thumb → the 300px thumbnail variant when present; otherwise the file
    itself. Falls back to the named file whenever a variant is missing
    (legacy uploads from before compression existed).
    download=1 → Content-Disposition: attachment, so the browser saves the
    file instead of displaying it (chat lightbox download button).
    """
    # reject anything resembling a traversal attempt
    if "/" in filename or "\\" in filename or ".." in filename or filename.startswith("."):
        raise HTTPException(status_code=400, detail="Invalid filename")

    candidates = [filename]
    if size == "thumb" and not filename.endswith(".thumb.jpeg"):
        candidates.insert(0, filename.rsplit(".", 1)[0] + ".thumb.jpeg")
    for name in candidates:
        path = os.path.join(UPLOAD_DIR, name)
        if os.path.isfile(path):
            mime = _MIME_BY_EXT.get(os.path.splitext(name)[1].lower(), "application/octet-stream")
            headers = {"Cache-Control": "public, max-age=86400"}
            if download:
                headers["Content-Disposition"] = f'attachment; filename="{name}"'
            return FileResponse(path, media_type=mime, headers=headers)
    raise HTTPException(status_code=404, detail="File not found")
