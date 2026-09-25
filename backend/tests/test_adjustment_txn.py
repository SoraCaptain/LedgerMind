"""Balance adjustments recorded as `adjustment` transactions.

Adjustments (REST endpoint + agent tool) create a type=adjustment txn with
category 「调整」 and a signed amount; the visible balance changes through
transaction flows (accounts.balance is never mutated) and deleting the txn
reverts the adjustment.
"""

from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.balance_adjustment import BalanceAdjustment
from app.models.category import Category
from app.models.transaction import Transaction


def _make_account(client, name, balance="100", currency="CNY"):
    resp = client.post(
        "/api/v1/accounts/",
        json={"name": name, "type": "bank", "default_currency": currency, "balance": balance},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _visible_balance(client, account_id):
    rows = client.get("/api/v1/reports/balance").json()
    return next(r["balance"] for r in rows if r["account_id"] == account_id)


class TestRestAdjustBalance:
    def test_adjust_creates_adjustment_txn(self, db, client):
        acc = _make_account(client, "AdjTxnBank")

        resp = client.post(f"/api/v1/accounts/{acc['id']}/adjust-balance", json={"amount": 30, "reason": "对账差额"})
        assert resp.status_code == 200, resp.text

        # stored opening balance untouched
        assert float(client.get(f"/api/v1/accounts/{acc['id']}").json()["balance"]) == 100.0
        # visible balance moved by the delta
        assert _visible_balance(client, acc["id"]) == 130.0

        # one adjustment txn with the 调整 category and signed amounts
        txns = db.query(Transaction).filter(Transaction.account_id == acc["id"]).all()
        assert len(txns) == 1
        tx = txns[0]
        assert tx.type == "adjustment"
        assert tx.original_amount == Decimal("30")
        assert tx.base_amount == Decimal("30")
        assert tx.exchange_rate is None
        cat = db.get(Category, tx.category_id)
        assert cat.name == "调整"
        assert cat.type == "adjustment"
        assert tx.title == "余额调整"
        assert tx.description == "对账差额"

        # audit row snapshots the visible balance
        audit = db.query(BalanceAdjustment).filter(BalanceAdjustment.account_id == acc["id"]).one()
        assert audit.amount == Decimal("30")
        assert audit.previous_balance == Decimal("100")
        assert audit.new_balance == Decimal("130")

    def test_negative_delta(self, db, client):
        acc = _make_account(client, "AdjTxnNeg")
        resp = client.post(f"/api/v1/accounts/{acc['id']}/adjust-balance", json={"amount": -30})
        assert resp.status_code == 200, resp.text
        assert _visible_balance(client, acc["id"]) == 70.0
        tx = db.query(Transaction).filter(Transaction.account_id == acc["id"]).one()
        assert tx.base_amount == Decimal("-30")

    def test_zero_delta_rejected(self, client):
        acc = _make_account(client, "AdjTxnZero")
        resp = client.post(f"/api/v1/accounts/{acc['id']}/adjust-balance", json={"amount": 0})
        assert resp.status_code == 422

    def test_missing_account_404(self, client):
        resp = client.post("/api/v1/accounts/999999/adjust-balance", json={"amount": 5})
        assert resp.status_code == 404

    def test_delete_adjustment_txn_reverts_balance(self, db, client):
        acc = _make_account(client, "AdjTxnRevert")
        client.post(f"/api/v1/accounts/{acc['id']}/adjust-balance", json={"amount": 30})
        assert _visible_balance(client, acc["id"]) == 130.0

        tx = db.query(Transaction).filter(Transaction.account_id == acc["id"]).one()
        resp = client.delete(f"/api/v1/transactions/{tx.id}")
        assert resp.status_code == 204
        assert _visible_balance(client, acc["id"]) == 100.0

    def test_adjustment_not_in_income_expense_summary(self, db, client):
        acc = _make_account(client, "AdjTxnSummary")
        before = client.get("/api/v1/reports/summary").json()

        client.post(f"/api/v1/accounts/{acc['id']}/adjust-balance", json={"amount": 30})

        after = client.get("/api/v1/reports/summary").json()
        # adjustment shows up in the count but never pollutes income/expense
        assert after["total_income"] == before["total_income"]
        assert after["total_expense"] == before["total_expense"]
        assert after["transaction_count"] == before["transaction_count"] + 1

    def test_adjustment_txn_shows_in_list_with_type_filter(self, client):
        acc = _make_account(client, "AdjTxnList")
        client.post(f"/api/v1/accounts/{acc['id']}/adjust-balance", json={"amount": 30})

        rows = client.get(f"/api/v1/transactions?account_id={acc['id']}&tx_type=adjustment").json()
        assert len(rows) == 1
        assert rows[0]["type"] == "adjustment"
        assert float(rows[0]["original_amount"]) == 30.0

        # and does not match the expense filter
        rows = client.get(f"/api/v1/transactions?account_id={acc['id']}&tx_type=expense").json()
        assert rows == []


class TestManualAdjustmentTxnViaApi:
    """POST /transactions accepts type=adjustment with a signed amount."""

    def test_negative_amount_allowed_for_adjustment(self, db, client):
        acc = _make_account(client, "AdjTxnManual")
        resp = client.post(
            "/api/v1/transactions",
            json={
                "type": "adjustment",
                "ledger_id": 1,
                "account_id": acc["id"],
                "original_amount": -50,
                "currency": "CNY",
            },
        )
        assert resp.status_code == 201, resp.text
        assert _visible_balance(client, acc["id"]) == 50.0

    def test_positive_amount_allowed_for_adjustment(self, client):
        acc = _make_account(client, "AdjTxnManualPos")
        resp = client.post(
            "/api/v1/transactions",
            json={
                "type": "adjustment",
                "ledger_id": 1,
                "account_id": acc["id"],
                "original_amount": 50,
                "currency": "CNY",
            },
        )
        assert resp.status_code == 201, resp.text
        assert _visible_balance(client, acc["id"]) == 150.0

    def test_zero_amount_rejected_for_adjustment(self, client):
        acc = _make_account(client, "AdjTxnManualZero")
        resp = client.post(
            "/api/v1/transactions",
            json={
                "type": "adjustment",
                "ledger_id": 1,
                "account_id": acc["id"],
                "original_amount": 0,
                "currency": "CNY",
            },
        )
        assert resp.status_code == 422

    def test_negative_amount_still_rejected_for_expense(self, client):
        acc = _make_account(client, "AdjTxnExpNeg")
        resp = client.post(
            "/api/v1/transactions",
            json={
                "type": "expense",
                "ledger_id": 1,
                "account_id": acc["id"],
                "original_amount": -50,
                "currency": "CNY",
            },
        )
        assert resp.status_code == 422


class TestAdjustmentCategoryHelpers:
    def test_get_or_create_is_idempotent(self, db, client):
        from app.services.account_balance import get_or_create_adjustment_category

        _make_account(client, "AdjTxnCat")
        c1 = get_or_create_adjustment_category(db, 1)
        c2 = get_or_create_adjustment_category(db, 1)
        assert c1.id == c2.id
        assert c1.name == "调整"
        assert c1.type == "adjustment"

    def test_account_without_active_ledger_errors(self, db, client):
        from app.services.account_balance import record_balance_adjustment

        # user 42 has no ledger at all
        orphan = Account(user_id=42, name="OrphanBank", type="bank", default_currency="CNY", balance=Decimal("10"))
        db.add(orphan)
        db.flush()

        with pytest.raises(ValueError):
            record_balance_adjustment(db, account=orphan, delta=Decimal("5"))
