"""GET /currencies/rate — rate lookup for the edit dialog preview: live by
default, the ECB reference of `date` when asked (backdated txns preview at
their own day's rate; a dated miss falls back to live with date=null)."""

import app.routers.currencies as cur_router


def test_rate_endpoint_returns_pair(client, db, monkeypatch):
    monkeypatch.setattr(cur_router, "get_rate", lambda f, t, d=None: 0.052 if (f, t) == ("JPY", "CNY") else None)
    resp = client.get("/api/v1/currencies/rate?from_currency=jpy&to_currency=cny")
    assert resp.status_code == 200
    assert resp.json() == {"from": "JPY", "to": "CNY", "rate": 0.052, "date": None}


def test_rate_endpoint_dated_lookup(client, db, monkeypatch):
    seen: list[str | None] = []

    def fake(f, t, d=None):
        seen.append(d)
        return 0.051 if d else 0.052

    monkeypatch.setattr(cur_router, "get_rate", fake)
    resp = client.get("/api/v1/currencies/rate?from_currency=JPY&to_currency=CNY&date=2026-10-01")
    assert resp.status_code == 200
    assert resp.json() == {"from": "JPY", "to": "CNY", "rate": 0.051, "date": "2026-10-01"}
    assert seen == ["2026-10-01"]


def test_rate_endpoint_dated_miss_falls_back_to_live(client, db, monkeypatch):
    calls: list[str | None] = []

    def fake(f, t, d=None):
        calls.append(d)
        return None if d else 0.052

    monkeypatch.setattr(cur_router, "get_rate", fake)
    resp = client.get("/api/v1/currencies/rate?from_currency=JPY&to_currency=CNY&date=2026-10-01")
    assert resp.status_code == 200
    assert resp.json()["rate"] == 0.052
    assert resp.json()["date"] is None  # the client can tell it got today's, not the asked day's
    assert calls == ["2026-10-01", None]


def test_rate_endpoint_rejects_malformed_date(client, db):
    resp = client.get("/api/v1/currencies/rate?from_currency=JPY&to_currency=CNY&date=10-01")
    assert resp.status_code == 422


def test_rate_endpoint_503_when_unfetchable(client, db, monkeypatch):
    monkeypatch.setattr(cur_router, "get_rate", lambda f, t, d=None: None)
    resp = client.get("/api/v1/currencies/rate?from_currency=XXX&to_currency=YYY")
    assert resp.status_code == 503
    assert "XXX" in resp.json()["detail"]
