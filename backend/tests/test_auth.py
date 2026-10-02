"""Auth endpoint tests — register/login/me, hashed storage, error paths."""

from sqlalchemy.orm import Session

from app.core import security
from app.core.config import settings
from app.models.user import User

REGISTER_INVITE = settings.REGISTER_INVITE_CODE  # set by conftest before app import

from fastapi.testclient import TestClient


def _stored_hash(db: Session, phone: str) -> str | None:
    u = db.query(User).filter(User.phone == phone).first()
    return u.password_hash if u else None


def test_register_login_me(client: TestClient, db: Session):
    r = client.post("/api/v1/auth/register", json={"phone": "+85211111111", "password": "s3cret!", "invite_code": REGISTER_INVITE, "name": "Web用户"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["user"]["phone"] == "+85211111111"
    assert body["user"]["name"] == "Web用户"
    token = body["token"]
    assert token and "." in token

    # Token authenticates /me
    r = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert r.json()["id"] == body["user"]["id"]

    # Login roundtrip
    r = client.post("/api/v1/auth/login", json={"phone": "+85211111111", "password": "s3cret!"})
    assert r.status_code == 200
    assert r.json()["token"]


def test_password_stored_hashed_not_plaintext(client: TestClient, db: Session):
    client.post("/api/v1/auth/register", json={"phone": "+85222222222", "password": "plain-secret", "invite_code": REGISTER_INVITE})
    stored = _stored_hash(db, "+85222222222")
    assert stored is not None
    assert stored != "plain-secret"
    assert "plain-secret" not in stored
    assert stored.startswith("$2")  # bcrypt format
    assert security.verify_password("plain-secret", stored)
    assert not security.verify_password("wrong", stored)


def test_login_wrong_password_401(client: TestClient):
    client.post("/api/v1/auth/register", json={"phone": "+85233333333", "password": "correct", "invite_code": REGISTER_INVITE})
    r = client.post("/api/v1/auth/login", json={"phone": "+85233333333", "password": "wrong"})
    assert r.status_code == 401


def test_login_unknown_user_401(client: TestClient):
    r = client.post("/api/v1/auth/login", json={"phone": "+85299999999", "password": "whatever"})
    assert r.status_code == 401


def test_register_duplicate_with_password_409(client: TestClient, db: Session):
    client.post("/api/v1/auth/register", json={"phone": "+85244444444", "password": "firstpw", "invite_code": REGISTER_INVITE})
    r = client.post("/api/v1/auth/register", json={"phone": "+85244444444", "password": "secondpw", "invite_code": REGISTER_INVITE})
    assert r.status_code == 409


def test_register_claims_passwordless_signal_user(client: TestClient, db: Session):
    """Signal-webhook users are auto-created without a password; registration
    attaches one so they can access their existing data from the web."""
    # Seeded test user (+00000000000) has no password
    assert _stored_hash(db, "+00000000000") is None
    r = client.post("/api/v1/auth/register", json={"phone": "+00000000000", "password": "claimed", "invite_code": REGISTER_INVITE})
    assert r.status_code == 201
    assert security.verify_password("claimed", _stored_hash(db, "+00000000000"))
    # And they can now log in
    r = client.post("/api/v1/auth/login", json={"phone": "+00000000000", "password": "claimed", "invite_code": REGISTER_INVITE})
    assert r.status_code == 200


def test_me_requires_token(client: TestClient):
    # the client fixture injects a Bearer header globally — strip it per request
    r = client.get("/api/v1/auth/me", headers={"Authorization": ""})
    assert r.status_code == 401
    r = client.get("/api/v1/auth/me", headers={"Authorization": "Bearer garbage.token"})
    assert r.status_code == 401


def test_register_password_too_short_422(client: TestClient):
    r = client.post("/api/v1/auth/register", json={"phone": "+85255555555", "password": "123", "invite_code": REGISTER_INVITE})
    assert r.status_code == 422


def test_register_wrong_invite_code_403(client: TestClient):
    r = client.post("/api/v1/auth/register", json={"phone": "+85266666666", "password": "longenough", "invite_code": "wrong-code"})
    assert r.status_code == 403
    # and no user was created
    assert client.post("/api/v1/auth/login", json={"phone": "+85266666666", "password": "longenough"}).status_code == 401


def test_register_closed_when_no_invite_code_configured(client: TestClient, monkeypatch):
    """Empty REGISTER_INVITE_CODE = registration disabled entirely."""
    monkeypatch.setattr(settings, "REGISTER_INVITE_CODE", "")
    r = client.post("/api/v1/auth/register", json={"phone": "+85288888888", "password": "longenough", "invite_code": "anything"})
    assert r.status_code == 403


def test_auth_rate_limited_429(client: TestClient):
    """login+register share one sliding window per client IP; the (limit+1)-th
    attempt within a minute gets 429 with Retry-After."""
    from app.routers.auth import _auth_limiter

    limit = _auth_limiter.max_requests
    # 1 register + logins against an UNKNOWN phone (fast 401, no bcrypt
    # verify) fill the window without burning CPU
    client.post("/api/v1/auth/register", json={"phone": "+85277777777", "password": "longenough", "invite_code": REGISTER_INVITE})
    for _ in range(limit - 1):
        assert client.post("/api/v1/auth/login", json={"phone": "+85200000000", "password": "x12345678"}).status_code == 401
    r = client.post("/api/v1/auth/login", json={"phone": "+85200000000", "password": "x12345678"})
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) >= 1
