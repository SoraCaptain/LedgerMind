"""Chat image upload — normalizes uploads (shortest edge 1024), stores the
normalized image + a 300px thumbnail, serves them for chat display, and
hands the agent the server path for OCR. The raw upload is discarded.

Why normalization: uploads are iPhone photos (2-4MB). Serving the raw bytes as
a chat thumbnail fails outright on tailscale/phone paths (frame renders, image
never loads) and wastes disk. Stored variants:
  <uuid>.jpeg        normalized original, shortest edge ≤1024 (~150-250KB)
  <uuid>.thumb.jpeg  300px thumbnail (~10-20KB) — chat bubble src
Legacy raw files are still served as-is when no variant exists.
"""

import io
import os
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from fastapi.responses import FileResponse
from PIL import Image
from pydantic import BaseModel

from app.core.config import settings
from app.core.deps import get_current_user
from app.services.attachment_storage import normalize_image
from app.models.user import User

router = APIRouter(prefix="/upload", tags=["upload"])

# Chat upload root. Empty UPLOAD_DIR keeps the legacy in-repo location
# (backend/uploads, gitignored); cloud deployments point it at a bind mount,
# same pattern as ATTACHMENT_DIR.
UPLOAD_DIR = settings.UPLOAD_DIR or os.path.join(os.path.dirname(__file__), "..", "..", "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

THUMB_EDGE = 300

_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".gif": "image/gif",
}


class UploadResponse(BaseModel):
    path: str       # absolute SERVER path — feeds the agent's OCR (image_path)
    filename: str
    url: str        # browser-accessible URL for chat display


def _variants(filename: str) -> tuple[str, str]:
    """(display, thumb) file paths for an uploaded <uuid>.jpeg."""
    base = filename.rsplit(".", 1)[0]
    return f"{base}.jpeg", f"{base}.thumb.jpeg"


# Both paths must answer directly: a no-slash POST otherwise gets FastAPI's
# 307 redirect whose Location (absolute, behind the tailscale/vite proxy)
# points at localhost:8008 — phone browsers follow it and fail ("Load failed").
@router.post("", response_model=UploadResponse)
@router.post("/", response_model=UploadResponse)
async def upload_image(file: UploadFile = File(...), user: User = Depends(get_current_user)):
    content = await file.read()
    try:
        img = normalize_image(Image.open(io.BytesIO(content)))
    except Exception:
        raise HTTPException(status_code=422, detail=f"文件 {file.filename!r} 无法解码为图片")

    base = uuid.uuid4().hex
    display_name, thumb_name = _variants(f"{base}.jpeg")
    img.save(os.path.join(UPLOAD_DIR, display_name), "JPEG", quality=80)
    thumb = img.copy()
    thumb.thumbnail((THUMB_EDGE, THUMB_EDGE))
    thumb.save(os.path.join(UPLOAD_DIR, thumb_name), "JPEG", quality=75)

    return UploadResponse(
        path=os.path.abspath(os.path.join(UPLOAD_DIR, display_name)),
        filename=display_name,
        url=f"/api/v1/upload/{display_name}",
    )


@router.get("/{filename}")
def get_uploaded_image(filename: str, size: str = Query(default="display")):
    """Serve an uploaded image (chat thumbnails/viewer).

    Tokenless capability URL: filenames are server-generated uuid4 hex
    (unguessable), and browser <img> tags cannot send Authorization headers.
    The POST side is token-checked.

    size=thumb → the 300px thumbnail variant when present; otherwise the file
    itself. Falls back to the named file whenever a variant is missing
    (legacy uploads from before compression existed).
    """
    # uuid filenames only — reject anything resembling a traversal attempt
    if "/" in filename or "\\" in filename or ".." in filename or filename.startswith("."):
        raise HTTPException(status_code=400, detail="Invalid filename")

    candidates = [filename]
    if size == "thumb" and not filename.endswith(".thumb.jpeg"):
        candidates.insert(0, filename.rsplit(".", 1)[0] + ".thumb.jpeg")
    for name in candidates:
        path = os.path.join(UPLOAD_DIR, name)
        if os.path.isfile(path):
            mime = _MIME_BY_EXT.get(os.path.splitext(name)[1].lower(), "application/octet-stream")
            return FileResponse(path, media_type=mime, headers={"Cache-Control": "public, max-age=86400"})
    raise HTTPException(status_code=404, detail="File not found")
