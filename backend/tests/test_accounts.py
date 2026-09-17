import json

import pytest

from decimal import Decimal

from app.agent.tools.accounts_tools import (
    _normalize_currency,
    adjust_account_balance_tool,
    create_account_tool,
)
from app.models.account import Account


def _make_account(client, name="支付宝", acc_type="alipay", currency="CNY"):
    resp = client.post(
        "/api/v1/accounts/",
        json={"name": name, "type": acc_type, "default_currency": currency},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


class TestAccountCRUD:
    def test_create_account(self, client):
        acc = _make_account(client)
        assert acc["name"] == "支付宝"
        assert acc["type"] == "alipay"
        assert acc["default_currency"] == "CNY"
        assert "id" in acc

    def test_create_duplicate_account_returns_409(self, client):
        _make_account(client, name="UniqueBank")
        resp = client.post(
            "/api/v1/accounts/",
            json={"name": "UniqueBank", "type": "bank", "default_currency": "CNY"},
        )
        assert resp.status_code == 409

    def test_list_accounts(self, client):
        _make_account(client, name="ListBank1")
        _make_account(client, name="ListBank2")
        resp = client.get("/api/v1/accounts/")
        assert resp.status_code == 200
        names = [a["name"] for a in resp.json()]
        assert "ListBank1" in names
        assert "ListBank2" in names

    def test_get_account(self, client):
        acc = _make_account(client, name="GetBank")
        resp = client.get(f"/api/v1/accounts/{acc['id']}")
        assert resp.status_code == 200
        assert resp.json()["name"] == "GetBank"

    def test_get_nonexistent_account_returns_404(self, client):
        resp = client.get("/api/v1/accounts/999999")
        assert resp.status_code == 404

    def test_update_account(self, client):
        acc = _make_account(client, name="UpdateBank")
        resp = client.put(
            f"/api/v1/accounts/{acc['id']}",
            json={"notes": "My updated notes"},
        )
        assert resp.status_code == 200
        assert resp.json()["notes"] == "My updated notes"

    def test_delete_account(self, client):
        acc = _make_account(client, name="DeleteBank")
        resp = client.delete(f"/api/v1/accounts/{acc['id']}")
        assert resp.status_code == 204
        resp2 = client.get(f"/api/v1/accounts/{acc['id']}")
        assert resp2.status_code == 404

    def test_invalid_currency_code_rejected(self, client):
        resp = client.post(
            "/api/v1/accounts/",
            json={"name": "BadCurrBank", "type": "bank", "default_currency": "YUAN"},
        )
        assert resp.status_code == 422


class TestDirtyDataTolerance:
    def test_list_tolerates_empty_currency_row(self, db, client):
        """Regression: a row with '' currency (agent path, pre-validation) used
        to 500 the whole list endpoint via AccountRead validation."""
        dirty = Account(user_id=1, name="DirtyBank", type="bank", default_currency="", balance=Decimal("0"))
        db.add(dirty)
        db.flush()

        resp = client.get("/api/v1/accounts/")
        assert resp.status_code == 200
        rows = resp.json()
        row = next(a for a in rows if a["name"] == "DirtyBank")
        assert row["default_currency"] == ""

    def test_normalize_currency(self):
        assert _normalize_currency("") == "HKD"
        assert _normalize_currency(None) == "HKD"
        assert _normalize_currency("cny") == "CNY"
        assert _normalize_currency(" HKD ") == "HKD"
        assert _normalize_currency("YUAN") == "HKD"


class TestAdjustBalanceTool:
    """Tool-level tests. Tools use the conftest-patched SessionLocal (StaticPool),
    so they share the same in-memory DB as the fixtures; each test commits
    directly via the tool and asserts only on returned JSON."""

    def _create(self, name: str, initial: float = 100.0) -> None:
        r = json.loads(create_account_tool.invoke(
            {"name": name, "acc_type": "bank", "currency": "HKD", "initial_balance": initial}
        ))
        assert r.get("ok"), r

    def test_positive_delta(self):
        self._create("AdjBankPos")
        r = json.loads(adjust_account_balance_tool.invoke(
            {"name": "AdjBankPos", "amount": 30, "reason": "充值"}
        ))
        assert r.get("ok"), r
        assert r["previous_balance"] == 100.0
        assert r["new_balance"] == 130.0

    def test_negative_delta(self):
        self._create("AdjBankNeg")
        r = json.loads(adjust_account_balance_tool.invoke(
            {"name": "AdjBankNeg", "amount": -30}
        ))
        assert r.get("ok"), r
        assert r["previous_balance"] == 100.0
        assert r["new_balance"] == 70.0

    def test_account_not_found(self):
        r = json.loads(adjust_account_balance_tool.invoke(
            {"name": "NoSuchAccountAdj", "amount": 10}
        ))
        assert "error" in r
        assert "not found" in r["error"]


def test_adjust_balance_routes_to_tool_node():
    from app.agent.graphs.ledger_graph import route_by_intent
    assert route_by_intent({"intent": "adjust_balance"}) == "tool_node"
