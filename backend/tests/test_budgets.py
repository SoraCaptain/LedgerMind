import pytest


def _make_budget(client, period="202608", total_limit=10000.0, per_category_limits=None):
    resp = client.post(
        "/api/v1/budgets/",
        json={
            "user_id": 1,
            "ledger_id": 1,
            "period": period,
            "total_limit": total_limit,
            "per_category_limits": per_category_limits or {"饮食": 5000},
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


class TestBudgetCRUD:
    def test_list_budgets(self, client):
        _make_budget(client, period="202607")
        _make_budget(client, period="202608")
        resp = client.get("/api/v1/budgets/?user_id=1")
        assert resp.status_code == 200
        periods = [b["period"] for b in resp.json()]
        assert "202607" in periods
        assert "202608" in periods

    def test_list_budgets_empty(self, client):
        resp = client.get("/api/v1/budgets/?user_id=1")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_list_filter_by_period(self, client):
        _make_budget(client, period="202607")
        _make_budget(client, period="202608")
        resp = client.get("/api/v1/budgets/?user_id=1&period=202608")
        assert resp.status_code == 200
        budgets = resp.json()
        assert len(budgets) == 1
        assert budgets[0]["period"] == "202608"

    def test_upsert_same_period_updates(self, client):
        b1 = _make_budget(client, period="202608", total_limit=10000)
        b2 = _make_budget(client, period="202608", total_limit=20000)
        assert b2["id"] == b1["id"]
        assert b2["total_limit"] == 20000

    def test_upsert_preserves_per_category_limits_when_omitted(self, client):
        b1 = _make_budget(client, period="202608", total_limit=10000)
        resp = client.post(
            "/api/v1/budgets/",
            json={"user_id": 1, "ledger_id": 1, "period": "202608", "total_limit": 30000},
        )
        assert resp.status_code == 201
        b2 = resp.json()
        assert b2["id"] == b1["id"]
        assert b2["total_limit"] == 30000
        assert b2["per_category_limits"] == {"饮食": 5000}

    def test_invalid_period_returns_422(self, client):
        resp = client.post(
            "/api/v1/budgets/",
            json={"user_id": 1, "ledger_id": 1, "period": "2026-08", "total_limit": 10000},
        )
        assert resp.status_code == 422

    def test_ledger_not_owned_returns_404(self, client):
        resp = client.post(
            "/api/v1/budgets/",
            json={"user_id": 1, "ledger_id": 999999, "period": "202608", "total_limit": 10000},
        )
        assert resp.status_code == 404

    def test_delete_budget(self, client):
        b = _make_budget(client, period="202608")
        resp = client.delete(f"/api/v1/budgets/{b['id']}")
        assert resp.status_code == 204
        resp = client.get("/api/v1/budgets/?user_id=1")
        assert all(x["id"] != b["id"] for x in resp.json())

    def test_delete_nonexistent_budget_returns_404(self, client):
        resp = client.delete("/api/v1/budgets/999999")
        assert resp.status_code == 404
