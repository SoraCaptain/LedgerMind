"""CORS default: cross-origin requests get no CORS headers.

With ALLOWED_ORIGINS unset the app must not add any
Access-Control-Allow-Origin header — browsers then block cross-origin reads,
which is the default-deny posture for the public deployment.
"""

from fastapi.testclient import TestClient


def test_no_cors_headers_by_default(client: TestClient):
    r = client.get("/api/v1/auth/me", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
