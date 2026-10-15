"""GET /accounts/{id}/summary must total income/expense in the account's currency.

Regression: the account page summed raw ``base_amount`` client-side — an HKD
account whose txns live in TWD/JPY ledgers showed totals in (and numerically
mixed with) those ledger currencies. The summary endpoint reuses the
transaction_flows conversion: the recorded side whose currency matches the
account, else base_amount converted via a live rate.
"""

from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType
from app.models.user import User
from app.services import account_balance
from tests.conftest import TEST_USER_ID, token_for


@pytest.fixture()
def hkd_account(db):
    acc = Account(user_id=TEST_USER_ID, name="汇丰Red", type="credit_card", default_currency="HKD")
    led_twd = Ledger(owner_id=TEST_USER_ID, name="台币账本", currency="TWD")
    led_hkd = Ledger(owner_id=TEST_USER_ID, name="港币账本", currency="HKD")
    db.add_all([acc, led_twd, led_hkd])
    db.commit()
    db.refresh(acc); db.refresh(led_twd); db.refresh(led_hkd)
    return acc, led_twd, led_hkd


def _txn(db, **kw):
    defaults = dict(user_id=TEST_USER_ID, original_amount=Decimal("0"), currency="HKD",
                    base_amount=Decimal("0"), base_currency="HKD")
    db.add(Transaction(**{**defaults, **kw}))
    db.commit()


def test_summary_totals_in_account_currency(client, db, hkd_account, monkeypatch):
    acc, led_twd, led_hkd = hkd_account
    # HKD-currency expense booked in a TWD ledger: original_amount branch
    _txn(db, type=TransactionType.expense, ledger_id=led_twd.id, account_id=acc.id,
         original_amount=Decimal("100"), currency="HKD",
         base_amount=Decimal("400"), base_currency="TWD")
    # TWD-currency expense in the TWD ledger: neither side is HKD → live rate
    _txn(db, type=TransactionType.expense, ledger_id=led_twd.id, account_id=acc.id,
         original_amount=Decimal("1000"), currency="TWD",
         base_amount=Decimal("1000"), base_currency="TWD")
    # income in an HKD ledger: original branch
    _txn(db, type=TransactionType.income, ledger_id=led_hkd.id, account_id=acc.id,
         original_amount=Decimal("50"), currency="HKD",
         base_amount=Decimal("50"), base_currency="HKD")
    # TWD-currency refund: never income, deducts from total_expense (converted)
    expense_id = db.query(Transaction.id).filter_by(type=TransactionType.expense).first()[0]
    _txn(db, type=TransactionType.refund, ledger_id=led_twd.id, account_id=acc.id,
         refunded_txn_id=expense_id, original_amount=Decimal("200"), currency="TWD",
         base_amount=Decimal("200"), base_currency="TWD")
    monkeypatch.setattr(account_balance, "get_rate", lambda frm, to: "0.25")

    resp = client.get(f"/api/v1/accounts/{acc.id}/summary")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "currency": "HKD",
        # 100 (HKD original) + 1000 × 0.25 (TWD base converted) − 200 × 0.25
        # (refund netted), NOT base_amount numerals across currencies
        "total_income": "50.00",
        "total_expense": "300.00",
    }


def test_summary_excludes_transfer_and_adjustment(client, db, hkd_account):
    acc, led_twd, led_hkd = hkd_account
    _txn(db, type=TransactionType.expense, ledger_id=led_hkd.id, account_id=acc.id,
         original_amount=Decimal("10"), currency="HKD",
         base_amount=Decimal("10"), base_currency="HKD")
    _txn(db, type=TransactionType.transfer, ledger_id=led_hkd.id, account_id=acc.id,
         to_account_id=None, original_amount=Decimal("999"), currency="HKD",
         base_amount=Decimal("999"), base_currency="HKD")
    _txn(db, type=TransactionType.adjustment, ledger_id=None, account_id=acc.id,
         original_amount=Decimal("888"), currency="HKD",
         base_amount=Decimal("888"), base_currency="HKD")

    resp = client.get(f"/api/v1/accounts/{acc.id}/summary")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"currency": "HKD", "total_income": "0.00", "total_expense": "10.00"}


def test_summary_other_users_account_404(client, db, hkd_account):
    acc, _, _ = hkd_account
    stranger = User(phone="+99900000001", name="stranger")
    db.add(stranger); db.commit()
    resp = client.get(
        f"/api/v1/accounts/{acc.id}/summary",
        headers={"Authorization": f"Bearer {token_for(stranger.id)}"},
    )
    assert resp.status_code == 404


def test_summary_empty_account(client, db, hkd_account):
    acc, _, _ = hkd_account
    resp = client.get(f"/api/v1/accounts/{acc.id}/summary")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"currency": "HKD", "total_income": "0.00", "total_expense": "0.00"}


def test_summary_unfetchable_rate_503(client, db, hkd_account, monkeypatch):
    acc, led_twd, _ = hkd_account
    _txn(db, type=TransactionType.expense, ledger_id=led_twd.id, account_id=acc.id,
         original_amount=Decimal("1000"), currency="TWD",
         base_amount=Decimal("1000"), base_currency="TWD")
    monkeypatch.setattr(account_balance, "get_rate", lambda frm, to: None)

    resp = client.get(f"/api/v1/accounts/{acc.id}/summary")
    assert resp.status_code == 503
    assert "TWD→HKD" in resp.json()["detail"]
