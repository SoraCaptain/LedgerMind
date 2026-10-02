"""Deleting a chat message deletes its image files too (when unreferenced)."""

import os

import app.routers.upload as upload_mod
from app.database import SessionLocal
from app.models.chat_message import ChatMessage
from app.models.user import User


def _mk_msg(user_id: int, image_url: str | None) -> int:
    db = SessionLocal()
    try:
        row = ChatMessage(user_id=user_id, session_id=f"user:{user_id}", role="user",
                          content="", image_url=image_url)
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id
    finally:
        db.close()


def test_delete_message_removes_unreferenced_image(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    fname = "abc123.jpeg"
    (tmp_path / fname).write_bytes(b"jpeg")
    (tmp_path / "abc123.thumb.jpeg").write_bytes(b"thumb")

    mid = _mk_msg(1, f"/api/v1/upload/{fname}")
    resp = client.delete(f"/api/v1/agent/messages/{mid}?user_id=1")
    assert resp.status_code == 204
    assert not (tmp_path / fname).exists()
    assert not (tmp_path / "abc123.thumb.jpeg").exists()


def test_delete_message_keeps_shared_image(client, db, tmp_path, monkeypatch):
    """Another message still referencing the same URL keeps the files."""
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    url = "/api/v1/upload/shared.jpeg"
    (tmp_path / "shared.jpeg").write_bytes(b"jpeg")

    a = _mk_msg(1, url)
    _mk_msg(1, url)
    resp = client.delete(f"/api/v1/agent/messages/{a}?user_id=1")
    assert resp.status_code == 204
    assert (tmp_path / "shared.jpeg").exists()


def test_delete_message_without_image(client, db):
    mid = _mk_msg(1, None)
    resp = client.delete(f"/api/v1/agent/messages/{mid}?user_id=1")
    assert resp.status_code == 204


def test_delete_message_wrong_user_404(client, db):
    """A message owned by another user cannot be deleted with my token."""
    stranger = User(phone="+77711200003")
    db.add(stranger)
    db.flush()
    mid = _mk_msg(stranger.id, None)
    resp = client.delete(f"/api/v1/agent/messages/{mid}?user_id=1")
    assert resp.status_code == 404
