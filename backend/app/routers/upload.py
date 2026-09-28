"""File upload endpoint — saves images for receipt OCR and serves them back
for chat display (thumbnail src / full-size viewer)."""

import os
import uuid

from fastapi import APIRouter, HTTPException, UploadFile, File
from fastapi.responses import FileResponse
from pydantic import BaseModel

router = APIRouter(prefix="/upload", tags=["upload"])

UPLOAD_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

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


# Both paths must answer directly: a no-slash POST otherwise gets FastAPI's
# 307 redirect whose Location (absolute, behind the tailscale/vite proxy)
# points at localhost:8008 — phone browsers follow it and fail ("Load failed").
@router.post("", response_model=UploadResponse)
@router.post("/", response_model=UploadResponse)
async def upload_image(file: UploadFile = File(...)):
    ext = os.path.splitext(file.filename or "image.png")[1] or ".png"
    filename = f"{uuid.uuid4()}{ext}"
    filepath = os.path.join(UPLOAD_DIR, filename)
    content = await file.read()
    with open(filepath, "wb") as f:
        f.write(content)
    return UploadResponse(
        path=os.path.abspath(filepath),
        filename=filename,
        url=f"/api/v1/upload/{filename}",
    )


@router.get("/{filename}")
def get_uploaded_image(filename: str):
    """Serve an uploaded image back to the browser (chat thumbnails/viewer)."""
    # uuid filenames only — reject anything resembling a traversal attempt
    if "/" in filename or "\\" in filename or ".." in filename or filename.startswith("."):
        raise HTTPException(status_code=400, detail="Invalid filename")
    filepath = os.path.join(UPLOAD_DIR, filename)
    if not os.path.isfile(filepath):
        raise HTTPException(status_code=404, detail="File not found")
    mime = _MIME_BY_EXT.get(os.path.splitext(filename)[1].lower(), "application/octet-stream")
    return FileResponse(
        filepath,
        media_type=mime,
        headers={"Cache-Control": "public, max-age=86400"},
    )
