"""POST /upload must answer on BOTH /api/v1/upload and /api/v1/upload/.

Regression: the no-slash path used to 307-redirect to the slash version.
Behind the tailscale/vite proxy the Location resolved to an absolute
localhost:8008 URL, which phone browsers followed and failed on
("⚠️ Image upload failed: Load failed" in the chat UI).
"""

import os

import app.routers.upload as upload_mod


def test_upload_answers_both_paths_without_redirect(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    for url in ("/api/v1/upload", "/api/v1/upload/"):
        resp = client.post(url, files={"file": ("r.png", b"fakepng", "image/png")})
        assert resp.status_code == 200, f"{url} -> {resp.status_code}: {resp.text}"
        body = resp.json()
        assert body["filename"].endswith(".png")
        assert os.path.isfile(os.path.join(str(tmp_path), body["filename"]))


def test_upload_returns_servable_url(client, db, tmp_path, monkeypatch):
    """The response carries a browser-usable url; GETting it returns the bytes."""
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    up = client.post("/api/v1/upload/", files={"file": ("r.jpg", b"jpegbytes", "image/jpeg")})
    assert up.status_code == 200
    body = up.json()
    assert body["url"] == f"/api/v1/upload/{body['filename']}"

    got = client.get(body["url"])
    assert got.status_code == 200
    assert got.content == b"jpegbytes"
    assert got.headers["content-type"] == "image/jpeg"


def test_upload_get_rejects_traversal_and_missing(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    assert client.get("/api/v1/upload/nope.png").status_code == 404
    for bad in ("%2e%2e.png", "a%2fb.png", ".hidden.png"):
        resp = client.get(f"/api/v1/upload/{bad}")
        assert resp.status_code in (400, 404), f"{bad} -> {resp.status_code}"
