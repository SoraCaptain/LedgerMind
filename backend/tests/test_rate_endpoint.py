"""GET /currencies/rate — live-rate lookup for the edit dialog preview."""

import app.routers.currencies as cur_router


def test_rate_endpoint_returns_pair(client, db, monkeypatch):
    monkeypatch.setattr(cur_router, "get_rate", lambda f, t: 0.052 if (f, t) == ("JPY", "CNY") else None)
    resp = client.get("/api/v1/currencies/rate?from_currency=jpy&to_currency=cny")
    assert resp.status_code == 200
    assert resp.json() == {"from": "JPY", "to": "CNY", "rate": 0.052}


def test_rate_endpoint_503_when_unfetchable(client, db, monkeypatch):
    monkeypatch.setattr(cur_router, "get_rate", lambda f, t: None)
    resp = client.get("/api/v1/currencies/rate?from_currency=XXX&to_currency=YYY")
    assert resp.status_code == 503
    assert "XXX" in resp.json()["detail"]
