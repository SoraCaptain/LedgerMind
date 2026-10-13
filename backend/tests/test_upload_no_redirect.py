"""Chat upload endpoint: both slash paths answer (no 307), uploads are
re-encoded into display(≤1600px)+thumb(300px) variants, and GET serves them
for chat display — the raw multi-MB original is never what a phone browser
has to pull over tailscale."""

import io
import os

import pytest
from PIL import Image

import app.routers.upload as upload_mod
from app.core.config import settings


def _jpeg(width=2400, height=1600, color=(90, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, "JPEG", quality=95)
    return buf.getvalue()


def test_upload_dir_env_is_honored(monkeypatch, tmp_path):
    """Regression (cloud 404s): settings.UPLOAD_DIR was plumbed through
    config/compose/.env but never read — the module kept the hardcoded
    in-repo path while migrated files sat unread in the bind mount."""
    target = tmp_path / "cloud-uploads"
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(target))
    assert upload_mod._resolve_upload_dir() == str(target)

    # unset → legacy in-repo layout (the Jetson default)
    monkeypatch.setattr(settings, "UPLOAD_DIR", "")
    resolved = upload_mod._resolve_upload_dir()
    assert resolved.endswith("uploads")
    assert "backend" in resolved


@pytest.fixture(autouse=True)
def _tmp_upload_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(tmp_path))
    yield


def test_upload_answers_both_paths_without_redirect(client, db):
    for url in ("/api/v1/upload", "/api/v1/upload/"):
        resp = client.post(url, files={"file": ("r.jpg", _jpeg(400, 300), "image/jpeg")})
        assert resp.status_code == 200, f"{url} -> {resp.status_code}: {resp.text}"
        assert resp.json()["filename"].endswith(".jpeg")


def test_upload_compresses_into_display_and_thumb(client, db):
    up = client.post("/api/v1/upload/", files={"file": ("big.jpg", _jpeg(3000, 2000), "image/jpeg")})
    assert up.status_code == 200
    body = up.json()
    fname = body["filename"]
    assert body["url"] == f"/api/v1/upload/{fname}"

    # normalized original: SHORTEST edge 1024, aspect kept (3000x2000 → 1536x1024)
    disp = Image.open(os.path.join(upload_mod.UPLOAD_DIR, fname))
    assert disp.size == (1536, 1024)
    thumb_name = fname.rsplit(".", 1)[0] + ".thumb.jpeg"
    thumb = Image.open(os.path.join(upload_mod.UPLOAD_DIR, thumb_name))
    assert max(thumb.size) == 300

    # GET default → normalized; ?size=thumb → the small variant
    got = client.get(body["url"])
    assert got.status_code == 200
    assert Image.open(io.BytesIO(got.content)).size == (1536, 1024)
    assert len(got.content) < len(_jpeg(3000, 2000))

    got_t = client.get(f"{body['url']}?size=thumb")
    assert got_t.status_code == 200
    assert max(Image.open(io.BytesIO(got_t.content)).size) == 300
    assert len(got_t.content) < len(got.content)

    # download=1 → attachment disposition with the stored filename
    got_d = client.get(f"{body['url']}?download=1")
    assert got_d.status_code == 200
    assert got_d.headers["content-type"] == "image/jpeg"
    assert 'attachment; filename="' in got_d.headers["content-disposition"]
    assert got_d.headers["content-disposition"].endswith('.jpeg"')

    # small images pass through untouched (never upscaled)
    small = client.post("/api/v1/upload/", files={"file": ("s.jpg", _jpeg(600, 400), "image/jpeg")})
    assert small.status_code == 200
    kept = Image.open(os.path.join(upload_mod.UPLOAD_DIR, small.json()["filename"]))
    assert kept.size == (600, 400)


def test_upload_identical_image_dedups(client, db):
    """Same photo re-sent → one display + one thumb on disk, same URL."""
    raw = _jpeg(3000, 2000)
    posts = [
        client.post("/api/v1/upload/", files={"file": ("p.jpg", raw, "image/jpeg")}).json()
        for _ in range(2)
    ]
    assert posts[0] == posts[1]

    files = sorted(p.name for p in os.scandir(upload_mod.UPLOAD_DIR))
    base = posts[0]["filename"].rsplit(".", 1)[0]
    assert files == [f"{base}.jpeg", f"{base}.thumb.jpeg"]

    disp = Image.open(os.path.join(upload_mod.UPLOAD_DIR, posts[0]["filename"]))
    assert disp.size == (1536, 1024)


def test_dedup_hit_regenerates_missing_thumb(client, db):
    """A crash between the two writes leaves a thumbless pair — the next
    identical upload must heal it, not ship a broken chat bubble src."""
    raw = _jpeg(1200, 900)
    up1 = client.post("/api/v1/upload/", files={"file": ("p.jpg", raw, "image/jpeg")}).json()
    os.remove(os.path.join(upload_mod.UPLOAD_DIR,
                           up1["filename"].rsplit(".", 1)[0] + ".thumb.jpeg"))

    up2 = client.post("/api/v1/upload/", files={"file": ("p.jpg", raw, "image/jpeg")}).json()

    assert up2 == up1
    thumb = Image.open(os.path.join(
        upload_mod.UPLOAD_DIR, up1["filename"].rsplit(".", 1)[0] + ".thumb.jpeg"))
    assert max(thumb.size) == 300


def test_get_serves_legacy_raw_file_without_variants(client, db, tmp_path):
    """Files uploaded before compression existed are served as-is."""
    legacy = "old-uuid.jpeg"
    (tmp_path / legacy).write_bytes(_jpeg(200, 100))
    resp = client.get(f"/api/v1/upload/{legacy}")
    assert resp.status_code == 200
    assert resp.content == _jpeg(200, 100)


def test_upload_rejects_undecodable(client, db):
    resp = client.post("/api/v1/upload/", files={"file": ("x.jpg", b"not an image", "image/jpeg")})
    assert resp.status_code == 422


def test_upload_get_rejects_traversal_and_missing(client, db):
    assert client.get("/api/v1/upload/nope.png").status_code == 404
    for bad in ("%2e%2e.png", "a%2fb.png", ".hidden.png"):
        resp = client.get(f"/api/v1/upload/{bad}")
        assert resp.status_code in (400, 404), f"{bad} -> {resp.status_code}"
