"""File upload endpoint — saves images for receipt OCR."""

import os
import uuid

from fastapi import APIRouter, UploadFile, File
from pydantic import BaseModel

router = APIRouter(prefix="/upload", tags=["upload"])

UPLOAD_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)


class UploadResponse(BaseModel):
    path: str
    filename: str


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
    return UploadResponse(path=os.path.abspath(filepath), filename=filename)
