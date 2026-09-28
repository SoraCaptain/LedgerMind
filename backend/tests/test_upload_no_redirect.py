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
