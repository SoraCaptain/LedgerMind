import json

import pytest

from decimal import Decimal

from app.agent.tools.accounts_tools import (
    _normalize_currency,
    adjust_account_balance_tool,
    create_account_tool,
    get_account_balance_tool,
    list_accounts_tool,
)
from app.core.config import settings
from app.database import SessionLocal
from app.models.account import Account
from app.models.balance_adjustment import BalanceAdjustment
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType
from app.models.user import User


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
        assert _normalize_currency("") is None
        assert _normalize_currency(None) is None
        assert _normalize_currency("YUAN") is None
        assert _normalize_currency("cny") == "CNY"
        assert _normalize_currency(" HKD ") == "HKD"


class TestAdjustBalanceTool:
    """Tool-level tests. Tools use the conftest-patched SessionLocal (StaticPool),
    so they share the same in-memory DB as the fixtures; each test commits
    directly via the tool and asserts only on returned JSON.

    Adjustments now create durable `adjustment` transactions, so every test
    cleans up its AdjBank* accounts (txns → audits → account) afterwards to
    avoid leaking rows into other tests (e.g. /reports/summary)."""

    @pytest.fixture(autouse=True)
    def _cleanup_adjbank(self):
        yield
        db = SessionLocal()
        try:
            ids = [r[0] for r in db.query(Account.id).filter(Account.name.like("AdjBank%")).all()]
            if ids:
                db.query(Transaction).filter(Transaction.account_id.in_(ids)).delete(synchronize_session=False)
                db.query(BalanceAdjustment).filter(BalanceAdjustment.account_id.in_(ids)).delete(synchronize_session=False)
                db.query(Account).filter(Account.id.in_(ids)).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()

    def _create(self, name: str, initial: float = 100.0, currency: str = "CNY") -> None:
        # CNY = the seeded ledger's currency, so basic tests stay
        # single-currency (no exchange-rate fetch); cross-currency behavior
        # is covered by test_cross_currency_add_mode below.
        r = json.loads(create_account_tool.invoke(
            {"user_id": 1, "name": name, "acc_type": "bank", "currency": currency, "initial_balance": initial}
        ))
        assert r.get("ok"), r

    def test_positive_delta(self):
        self._create("AdjBankPos")
        r = json.loads(adjust_account_balance_tool.invoke(
            {"user_id": 1, "name": "AdjBankPos", "amount": 30, "reason": "充值"}
        ))
        assert r.get("ok"), r
        assert r["previous_balance"] == 100.0
        assert r["new_balance"] == 130.0

    def test_negative_delta(self):
        self._create("AdjBankNeg")
        r = json.loads(adjust_account_balance_tool.invoke(
            {"user_id": 1, "name": "AdjBankNeg", "amount": -30}
        ))
        assert r.get("ok"), r
        assert r["previous_balance"] == 100.0
        assert r["new_balance"] == 70.0

    def test_account_not_found(self):
        r = json.loads(adjust_account_balance_tool.invoke(
            {"user_id": 1, "name": "NoSuchAccountAdj", "amount": 10}
        ))
        assert "error" in r
        assert "not found" in r["error"]

    def test_set_mode_without_flows(self):
        self._create("AdjBankSet")
        r = json.loads(adjust_account_balance_tool.invoke(
            {"user_id": 1, "name": "AdjBankSet", "amount": 500, "mode": "set"}
        ))
        assert r.get("ok"), r
        assert r["mode"] == "set"
        assert r["previous_balance"] == 100.0
        assert r["new_balance"] == 500.0

    def test_set_mode_targets_visible_balance(self):
        """mode=set must target the VISIBLE balance (stored + transaction
        flows) — regression test for the「修改余额为1000」被当成 +1000 增量的 bug.
        The adjustment is recorded as an adjustment txn (stored opening
        balance never changes)."""
        name = "AdjBankSetFlows"
        r = json.loads(create_account_tool.invoke(
            {"user_id": 1, "name": name, "acc_type": "bank", "currency": "CNY", "initial_balance": 100.0}
        ))
        assert r.get("ok"), r
        account_id = r["account_id"]

        db = SessionLocal()
        try:
            ledger = db.query(Ledger).first()
            assert ledger is not None
            db.add(Transaction(
                type=TransactionType.income,
                user_id=1,
                ledger_id=ledger.id,
                account_id=account_id,
                original_amount=Decimal("50"),
                currency=ledger.currency,
                base_amount=Decimal("50"),
                base_currency=ledger.currency,
            ))
            db.commit()

            # visible = 100 stored + 50 income = 150 → set to 1000
            r2 = json.loads(adjust_account_balance_tool.invoke(
                {"user_id": 1, "name": name, "amount": 1000, "mode": "set"}
            ))
            assert r2.get("ok"), r2
            assert r2["previous_balance"] == 150.0    # visible before
            assert r2["new_balance"] == 1000.0        # visible after
            assert r2["delta"] == 850.0               # effective adjustment
            assert r2["transaction_id"] > 0           # recorded as a txn

            # balance queries must agree with the set target
            b = json.loads(get_account_balance_tool.invoke({"user_id": 1, "name": name}))
            assert b.get("ok"), b
            assert b["balance"] == 1000.0
            assert b["opening_balance"] == 100.0      # stored balance untouched
        finally:
            db.close()

    def test_cross_currency_add_mode(self):
        """Account currency ≠ ledger currency: the adjustment amount is in the
        account's own currency with NO conversion (e.g. a 日元 account under a
        CNY ledger records currency=JPY, base_currency=JPY, no exchange rate)."""
        self._create("AdjBankJPY", initial=100.0, currency="JPY")

        r = json.loads(adjust_account_balance_tool.invoke(
            {"user_id": 1, "name": "AdjBankJPY", "amount": 1000, "reason": "日元账户对账"}
        ))
        assert r.get("ok"), r
        assert r["currency"] == "JPY"
        assert r["balance_currency"] == "JPY"
        assert r["delta"] == 1000.0
        assert r["previous_balance"] == 100.0
        assert r["new_balance"] == 1100.0

        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(Transaction.account_id.in_(
                [a[0] for a in db.query(Account.id).filter(Account.name == "AdjBankJPY").all()]
            )).one()
            assert tx.ledger_id is None
            assert tx.currency == "JPY"
            assert tx.original_amount == Decimal("1000")
            assert tx.exchange_rate is None
            assert tx.base_amount == Decimal("1000")
            assert tx.base_currency == "JPY"
            assert tx.foreign_currency is None
        finally:
            db.close()

    def test_cross_currency_set_mode(self):
        """mode=set on a foreign-currency account: the target is in the account's
        currency, compared directly against the visible balance."""
        self._create("AdjBankJPYSet", initial=100.0, currency="JPY")

        r = json.loads(adjust_account_balance_tool.invoke(
            {"user_id": 1, "name": "AdjBankJPYSet", "amount": 4000, "mode": "set"}
        ))
        assert r.get("ok"), r
        assert r["currency"] == "JPY"
        assert r["delta"] == 3900.0
        assert r["previous_balance"] == 100.0
        assert r["new_balance"] == 4000.0
        b = json.loads(get_account_balance_tool.invoke({"user_id": 1, "name": "AdjBankJPYSet"}))
        assert b["balance"] == 4000.0


class TestListAccountsTool:
    """Tool-level tests. Uses the conftest-patched SessionLocal like
    TestAdjustBalanceTool; commits directly and asserts on returned JSON."""

    def test_balance_is_opening_plus_transaction_flows(self):
        name = "ListUnifiedBank"
        r = json.loads(create_account_tool.invoke(
            {"user_id": 1, "name": name, "acc_type": "bank", "currency": "HKD", "initial_balance": 100.0}
        ))
        assert r.get("ok"), r
        account_id = r["account_id"]

        # Record an income flow via a short-lived session (tools commit durably)
        db = SessionLocal()
        tx = None
        try:
            ledger = db.query(Ledger).first()
            assert ledger is not None
            tx = Transaction(
                type=TransactionType.income,
                user_id=1,
                ledger_id=ledger.id,
                account_id=account_id,
                original_amount=Decimal("50"),
                currency=settings.BASE_CURRENCY,
                base_amount=Decimal("50"),
                base_currency=settings.BASE_CURRENCY,
            )
            db.add(tx)
            db.commit()

            accounts = json.loads(list_accounts_tool.invoke({"user_id": 1}))
            row = next(a for a in accounts if a["name"] == name)
            assert row["balance"] == 150.0  # 100 opening + 50 income
            assert row["balance_currency"] == settings.BASE_CURRENCY
        finally:
            # This test commits durably; remove its rows so other tests
            # (e.g. /reports/summary) don't see this flow.
            if tx is not None and tx.id is not None:
                db.delete(tx)
            account = db.get(Account, account_id)
            if account is not None:
                db.delete(account)
            db.commit()
            db.close()


def test_adjust_balance_routes_to_tool_node():
    from app.agent.graphs.ledger_graph import route_by_intent
    assert route_by_intent({"intent": "adjust_balance"}) == "tool_node"


class TestReorderAccounts:
    def test_reorder_sets_sequential_orders(self, client):
        a = _make_account(client, name="ReorderA")
        b = _make_account(client, name="ReorderB")
        c = _make_account(client, name="ReorderC")

        resp = client.post(
            "/api/v1/accounts/reorder",
            json={"account_ids": [c["id"], a["id"], b["id"]]},
        )
        assert resp.status_code == 200, resp.text
        by_name = {r["name"]: r["sort_order"] for r in resp.json()
                   if r["name"] in {"ReorderA", "ReorderB", "ReorderC"}}
        assert by_name == {"ReorderC": 1, "ReorderA": 2, "ReorderB": 3}

    def test_list_returns_manual_order_first(self, client):
        a = _make_account(client, name="OrderListA")
        b = _make_account(client, name="OrderListB")
        client.post(
            "/api/v1/accounts/reorder",
            json={"account_ids": [b["id"], a["id"]]},
        )
        resp = client.get("/api/v1/accounts/")
        names = [r["name"] for r in resp.json() if r["name"].startswith("OrderList")]
        assert names == ["OrderListB", "OrderListA"]

    def test_new_account_has_null_sort_order(self, client):
        acc = _make_account(client, name="NoOrderAcc")
        resp = client.get(f"/api/v1/accounts/{acc['id']}")
        assert resp.json()["sort_order"] is None

    def test_create_ignores_sort_order_injection(self, client):
        resp = client.post(
            "/api/v1/accounts/",
            json={
                "name": "InjectedOrder",
                "type": "bank",
                "default_currency": "CNY",
                "sort_order": 999,
            },
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["sort_order"] is None

    def test_unlisted_accounts_reset_to_null(self, client):
        a = _make_account(client, name="KeepA")
        b = _make_account(client, name="KeepB")
        c = _make_account(client, name="DropC")
        client.post(
            "/api/v1/accounts/reorder",
            json={"account_ids": [a["id"], b["id"], c["id"]]},
        )
        # Now only b stays ordered; a and c fall back to NULL
        resp = client.post(
            "/api/v1/accounts/reorder",
            json={"account_ids": [b["id"]]},
        )
        assert resp.status_code == 200
        by_name = {r["name"]: r["sort_order"] for r in resp.json()
                   if r["name"] in {"KeepA", "KeepB", "DropC"}}
        assert by_name == {"KeepA": None, "KeepB": 1, "DropC": None}

    def test_empty_list_resets_all_to_null(self, client):
        a = _make_account(client, name="ResetA")
        b = _make_account(client, name="ResetB")
        client.post(
            "/api/v1/accounts/reorder",
            json={"account_ids": [a["id"], b["id"]]},
        )
        resp = client.post("/api/v1/accounts/reorder", json={"account_ids": []})
        assert resp.status_code == 200
        by_name = {r["name"]: r["sort_order"] for r in resp.json()
                   if r["name"] in {"ResetA", "ResetB"}}
        assert by_name == {"ResetA": None, "ResetB": None}

    def test_nonexistent_account_returns_404(self, client):
        acc = _make_account(client, name="NotFoundOrder")
        resp = client.post(
            "/api/v1/accounts/reorder",
            json={"account_ids": [acc["id"], 999999]},
        )
        assert resp.status_code == 404

    def test_other_users_account_returns_404(self, client, db):
        own = _make_account(client, name="OwnAcc")
        # seed another user's account directly (identity is token-based;
        # ?user_id= on create is ignored)
        stranger = User(phone="+9990000401")
        db.add(stranger)
        db.flush()
        other_acc = Account(
            user_id=stranger.id, name="OtherUserAcc", type="bank", default_currency="CNY"
        )
        db.add(other_acc)
        db.commit()
        db.refresh(other_acc)
        resp = client.post(
            "/api/v1/accounts/reorder",
            json={"account_ids": [own["id"], other_acc.id]},
        )
        assert resp.status_code == 404

    def test_duplicate_ids_rejected(self, client):
        acc = _make_account(client, name="DupAcc")
        resp = client.post(
            "/api/v1/accounts/reorder",
            json={"account_ids": [acc["id"], acc["id"]]},
        )
        assert resp.status_code == 422


class TestAccountNumber:
    """卡号/账号 field — statement auto-match key (spaces stripped, not unique)."""

    def test_create_and_update_number_roundtrip(self, client):
        acc = client.post("/api/v1/accounts/", json={
            "name": "NumberBank", "type": "bank", "default_currency": "HKD",
            "number": "123-456789-001",
        }).json()
        assert acc["number"] == "123-456789-001"

        # spaces are stripped on both create and update
        acc2 = client.post("/api/v1/accounts/", json={
            "name": "SpaceCard", "type": "credit_card", "default_currency": "HKD",
            "number": "4557 0000 0000 0002",
        }).json()
        assert acc2["number"] == "4557000000000002"

        upd = client.put(f"/api/v1/accounts/{acc['id']}", json={"number": ""})
        assert upd.status_code == 200
        assert upd.json()["number"] is None

    def test_same_number_different_currencies_allowed(self, client):
        a = client.post("/api/v1/accounts/", json={
            "name": "同号HKD", "type": "bank", "default_currency": "HKD",
            "number": "123456789001"}).json()
        b = client.post("/api/v1/accounts/", json={
            "name": "同号JPY", "type": "bank", "default_currency": "JPY",
            "number": "123-456789-001"}).json()
        assert a["id"] != b["id"]      # not a uniqueness key
