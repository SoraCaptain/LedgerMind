"""users/me profile editing — avatar upload + name validation.

Avatar regression coverage: the URL must be servable by the public
GET /upload/{filename} route (same storage as chat images), and a >100-char
name must 422 at the schema instead of blowing up at the DB (500).
"""

import io
import os

from PIL import Image

from app.routers import upload as upload_mod

from tests.conftest import TEST_USER_ID, token_for


def _png_bytes(size: int = 500) -> bytes:
    img = Image.new("RGB", (size, size), color=(30, 144, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def test_upload_avatar_sets_servable_url(client, db, monkeypatch, tmp_path):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    resp = client.post(
        "/api/v1/users/me/avatar",
        files={"file": ("me.png", _png_bytes(), "image/png")},
        headers={"Authorization": f"Bearer {token_for(TEST_USER_ID)}"},
    )
    assert resp.status_code == 200, resp.text
    avatar_url = resp.json()["avatar"]
    assert avatar_url.startswith("/api/v1/upload/") and avatar_url.endswith(".jpeg")

    # normalized down to the 300px avatar cap
    stored = os.path.join(str(tmp_path), os.path.basename(avatar_url))
    assert Image.open(stored).size == (300, 300)

    # persisted and echoed by /users/me and /auth/me
    for url in ("/api/v1/users/me", "/api/v1/auth/me"):
        got = client.get(url, headers={"Authorization": f"Bearer {token_for(TEST_USER_ID)}"})
        assert got.json()["avatar"] == avatar_url

    # the public upload route actually serves it
    served = client.get(avatar_url)
    assert served.status_code == 200
    assert served.headers["content-type"].startswith("image/")


def test_upload_avatar_rejects_non_image(client, db, monkeypatch, tmp_path):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    resp = client.post(
        "/api/v1/users/me/avatar",
        files={"file": ("note.txt", b"not an image", "text/plain")},
        headers={"Authorization": f"Bearer {token_for(TEST_USER_ID)}"},
    )
    assert resp.status_code == 422


def test_upload_avatar_rejects_truncated_image(client, db, monkeypatch, tmp_path):
    """PIL decodes lazily — a header-valid but truncated PNG must fail inside
    the endpoint's try (img.load()), not later as a 500."""
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    resp = client.post(
        "/api/v1/users/me/avatar",
        files={"file": ("cut.png", _png_bytes()[:64], "image/png")},
        headers={"Authorization": f"Bearer {token_for(TEST_USER_ID)}"},
    )
    assert resp.status_code == 422


def test_upload_avatar_rejects_oversize(client, db, monkeypatch, tmp_path):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    resp = client.post(
        "/api/v1/users/me/avatar",
        files={"file": ("huge.png", b"\x89PNG" + b"\x00" * (20 * 1024 * 1024), "image/png")},
        headers={"Authorization": f"Bearer {token_for(TEST_USER_ID)}"},
    )
    assert resp.status_code == 413


def test_update_name_over_100_chars_is_422_not_500(client, db):
    resp = client.put(
        "/api/v1/users/me",
        json={"name": "长" * 101},
        headers={"Authorization": f"Bearer {token_for(TEST_USER_ID)}"},
    )
    assert resp.status_code == 422


def test_update_name_roundtrip(client, db):
    headers = {"Authorization": f"Bearer {token_for(TEST_USER_ID)}"}
    put = client.put("/api/v1/users/me", json={"name": "阿明"}, headers=headers)
    assert put.status_code == 200
    assert put.json()["name"] == "阿明"
    # empty string clears the nickname back to NULL
    put = client.put("/api/v1/users/me", json={"name": ""}, headers=headers)
    assert put.status_code == 200
    assert put.json()["name"] is None
