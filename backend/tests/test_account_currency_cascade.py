"""Changing an account's currency must cascade onto its transactions.

``cascade_account_currency`` re-labels every txn recorded in the OLD account
currency (payer side only): same numerals, recomputed ledger-base conversion.
Genuinely foreign txns on the account and transfers INTO the account (whose
currency belongs to the payer) must stay untouched — except their recorded
destination amount (``to_amount``/``to_currency``), which re-labels with the
account. Both entry points — ``PUT /accounts/{id}`` and the agent's
``update_account_node`` — go through the same cascade.
"""

from decimal import Decimal

import pytest

import app.services.account_balance as ab_mod
import app.services.account_currency as acct_cur_mod
from app.agent.graphs.ledger_graph import update_account_node
from app.database import SessionLocal
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType
from app.models.user import User
from app.services.account_balance import current_balance
from app.services.account_currency import cascade_account_currency

_UID = 780  # dedicated user; cleaned up before/after every test


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(Transaction.user_id == _UID).delete(synchronize_session=False)
        db.query(Account).filter(Account.user_id == _UID).delete(synchronize_session=False)
        db.query(Ledger).filter(Ledger.owner_id == _UID).delete(synchronize_session=False)
        db.query(User).filter(User.id == _UID).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


@pytest.fixture(autouse=True)
def _isolated_user():
    _cleanup()
    yield
    _cleanup()


def _setup():
    """User + HKD account (opening 100) + CNY card + CNY ledger. Returns ids."""
    db = SessionLocal()
    try:
        db.add(User(id=_UID, phone="+78000000000"))
        db.flush()
        acc = Account(user_id=_UID, name="港币钱包", type="cash",
                      default_currency="HKD", balance=Decimal("100"))
        other = Account(user_id=_UID, name="人民币卡", type="debit_card", default_currency="CNY")
        led = Ledger(owner_id=_UID, name="级联账本", currency="CNY")
        db.add_all([acc, other, led])
        db.commit()
        for obj in (acc, other, led):
            db.refresh(obj)
        return acc.id, other.id, led.id
    finally:
        db.close()


def _add_txn(**kw) -> int:
    db = SessionLocal()
    try:
        tx = Transaction(user_id=_UID, **kw)
        db.add(tx)
        db.commit()
        db.refresh(tx)
        return tx.id
    finally:
        db.close()


def _get(model, obj_id):
    db = SessionLocal()
    try:
        obj = db.get(model, obj_id)
        db.refresh(obj)
        db.expunge(obj)
        return obj
    finally:
        db.close()


def _patch_rates(monkeypatch, *, cascade_rate: Decimal, balance_rate: Decimal | None = None):
    """Pin get_rate inside both service modules (no network in tests)."""
    monkeypatch.setattr(acct_cur_mod, "get_rate", lambda f, t: float(cascade_rate))
    if balance_rate is not None:
        monkeypatch.setattr(ab_mod, "get_rate", lambda f, t: float(balance_rate))


def test_cascade_relabels_transfer_in_destination_amount(monkeypatch):
    """A recorded destination amount denominated in the OLD account currency
    follows the re-denomination: numeral kept, to_currency snapshot updated."""
    _patch_rates(monkeypatch, cascade_rate=Decimal("7"), balance_rate=Decimal("0.14"))
    acc_id, other_id, ledger_id = _setup()

    tx_id = _add_txn(
        type=TransactionType.transfer, ledger_id=ledger_id, account_id=other_id,
        to_account_id=acc_id,
        original_amount=Decimal("50"), currency="CNY",
        exchange_rate=None, base_amount=Decimal("50"), base_currency="CNY",
        to_amount=Decimal("58"), to_currency="HKD",
    )

    db = SessionLocal()
    try:
        account = db.get(Account, acc_id)
        res = cascade_account_currency(db, account=account, new_currency="USD")
        db.commit()
    finally:
        db.close()

    tx = _get(Transaction, tx_id)
    assert tx.to_amount == Decimal("58")  # numeral kept (re-denomination)
    assert tx.to_currency == "USD"
    assert res["updated_transfers_in"] == 1

    db = SessionLocal()
    try:
        # destination balance: opening 100 + 58 recorded — no rate involved
        assert current_balance(db, db.get(Account, acc_id)) == Decimal("158")
    finally:
        db.close()


def test_cascade_relables_txns_and_recomputes_base(monkeypatch):
    """HKD account → USD (CNY ledger, rate 7): old-currency txns are re-labeled
    with recomputed base amounts; a real JPY txn and a transfer INTO the
    account keep their currency; the balance keeps its numeral."""
    _patch_rates(monkeypatch, cascade_rate=Decimal("7"), balance_rate=Decimal("0.14"))
    acc_id, other_id, ledger_id = _setup()

    expense_id = _add_txn(
        type=TransactionType.expense, ledger_id=ledger_id, account_id=acc_id,
        original_amount=Decimal("100"), currency="HKD",
        exchange_rate=None, base_amount=Decimal("100"), base_currency="CNY",
    )
    adjustment_id = _add_txn(
        type=TransactionType.adjustment, ledger_id=None, account_id=acc_id,
        original_amount=Decimal("20"), currency="HKD",
        exchange_rate=None, base_amount=Decimal("20"), base_currency="HKD",
    )
    transfer_out_id = _add_txn(
        type=TransactionType.transfer, ledger_id=ledger_id, account_id=acc_id,
        to_account_id=other_id,
        original_amount=Decimal("30"), currency="HKD",
        exchange_rate=None, base_amount=Decimal("30"), base_currency="CNY",
    )
    jpy_txn_id = _add_txn(  # genuinely foreign txn on the account — keep JPY
        type=TransactionType.expense, ledger_id=ledger_id, account_id=acc_id,
        original_amount=Decimal("1000"), currency="JPY",
        exchange_rate=Decimal("0.048"), base_amount=Decimal("48"), base_currency="CNY",
    )
    transfer_in_id = _add_txn(  # payer is the CNY card — currency belongs to it
        type=TransactionType.transfer, ledger_id=ledger_id, account_id=other_id,
        to_account_id=acc_id,
        original_amount=Decimal("50"), currency="CNY",
        exchange_rate=None, base_amount=Decimal("50"), base_currency="CNY",
    )

    db = SessionLocal()
    try:
        account = db.get(Account, acc_id)
        before = current_balance(db, account)
        res = cascade_account_currency(db, account=account, new_currency="USD")
        db.commit()
    finally:
        db.close()

    assert res == {"changed": True, "old_currency": "HKD", "new_currency": "USD", "updated": 3, "updated_transfers_in": 0}

    acc = _get(Account, acc_id)
    assert acc.default_currency == "USD"

    expense = _get(Transaction, expense_id)
    assert expense.currency == "USD"
    assert expense.original_amount == Decimal("100")  # numeral kept
    assert expense.exchange_rate == Decimal("7")
    assert expense.base_amount == Decimal("700")
    assert expense.base_currency == "CNY"
    assert expense.foreign_currency == "USD"
    assert expense.foreign_currency_rate == Decimal("7")

    adjustment = _get(Transaction, adjustment_id)
    assert adjustment.currency == "USD"
    assert adjustment.base_currency == "USD"  # account-scoped: base follows
    assert adjustment.base_amount == Decimal("20")
    assert adjustment.exchange_rate is None
    assert adjustment.foreign_currency is None

    transfer_out = _get(Transaction, transfer_out_id)
    assert transfer_out.currency == "USD"
    assert transfer_out.base_amount == Decimal("210")

    jpy = _get(Transaction, jpy_txn_id)
    assert (jpy.currency, jpy.base_amount, jpy.base_currency) == ("JPY", Decimal("48"), "CNY")

    transfer_in = _get(Transaction, transfer_in_id)
    assert transfer_in.currency == "CNY"

    db = SessionLocal()
    try:
        account = db.get(Account, acc_id)
        after = current_balance(db, account)
    finally:
        db.close()
    # re-denomination, not conversion: the balance keeps its numeral
    assert before == after


def test_cascade_to_ledger_currency_clears_conversion(monkeypatch):
    """New currency == ledger currency: no rate needed, conversion cleared."""
    acc_id, _, ledger_id = _setup()
    expense_id = _add_txn(
        type=TransactionType.expense, ledger_id=ledger_id, account_id=acc_id,
        original_amount=Decimal("100"), currency="HKD",
        exchange_rate=Decimal("0.9"), base_amount=Decimal("90"), base_currency="CNY",
    )

    db = SessionLocal()
    try:
        account = db.get(Account, acc_id)
        res = cascade_account_currency(db, account=account, new_currency="CNY")
        db.commit()
    finally:
        db.close()

    assert res["updated"] == 1
    tx = _get(Transaction, expense_id)
    assert tx.currency == "CNY"
    assert tx.exchange_rate is None
    assert tx.base_amount == Decimal("100")
    assert tx.base_currency == "CNY"
    assert tx.foreign_currency is None
    assert tx.foreign_currency_rate is None


def test_cascade_aborts_cleanly_when_rate_unavailable(monkeypatch):
    """Unfetchable rate → ValueError, nothing written (account + txns intact)."""
    monkeypatch.setattr(acct_cur_mod, "get_rate", lambda f, t: None)
    acc_id, _, ledger_id = _setup()
    expense_id = _add_txn(
        type=TransactionType.expense, ledger_id=ledger_id, account_id=acc_id,
        original_amount=Decimal("100"), currency="HKD",
        exchange_rate=None, base_amount=Decimal("100"), base_currency="CNY",
    )

    db = SessionLocal()
    try:
        account = db.get(Account, acc_id)
        with pytest.raises(ValueError, match="USD→CNY"):
            cascade_account_currency(db, account=account, new_currency="USD")
        db.rollback()
    finally:
        db.close()

    assert _get(Account, acc_id).default_currency == "HKD"
    tx = _get(Transaction, expense_id)
    assert (tx.currency, tx.base_amount) == ("HKD", Decimal("100"))


def test_cascade_same_currency_is_noop():
    acc_id, _, _ = _setup()
    db = SessionLocal()
    try:
        account = db.get(Account, acc_id)
        res = cascade_account_currency(db, account=account, new_currency="HKD")
    finally:
        db.close()
    assert res == {"changed": False, "old_currency": "HKD", "new_currency": "HKD", "updated": 0, "updated_transfers_in": 0}
    assert _get(Account, acc_id).default_currency == "HKD"


def test_rest_put_cascades(client, db, monkeypatch):
    """PUT /accounts/{id} with a new default_currency cascades the txns.
    Rows live in the `db` fixture's savepoint (the endpoint uses the same
    overridden session) — rolled back automatically at teardown."""
    monkeypatch.setattr(acct_cur_mod, "get_rate", lambda f, t: 0.9)  # HKD→CNY
    acc = Account(user_id=1, name="PUT级联钱包", type="cash", default_currency="HKD",
                  balance=Decimal("100"))
    db.add(acc)
    db.flush()
    tx = Transaction(
        type=TransactionType.expense, ledger_id=1, user_id=1, account_id=acc.id,
        original_amount=Decimal("100"), currency="HKD",
        exchange_rate=None, base_amount=Decimal("100"), base_currency="CNY",
    )
    db.add(tx)
    db.commit()

    resp = client.put(f"/api/v1/accounts/{acc.id}?user_id=1", json={"default_currency": "CNY"})
    assert resp.status_code == 200
    assert resp.json()["default_currency"] == "CNY"

    got = db.get(Transaction, tx.id)
    db.refresh(got)
    assert got.currency == "CNY"
    assert got.base_amount == Decimal("100")
    assert got.exchange_rate is None


def test_rest_put_rate_failure_returns_503(client, db, monkeypatch):
    """A txn needing an unfetchable rate aborts the whole update (503)."""
    monkeypatch.setattr(acct_cur_mod, "get_rate", lambda f, t: None)
    acc = Account(user_id=1, name="PUT失败钱包", type="cash", default_currency="HKD")
    db.add(acc)
    db.flush()
    tx = Transaction(  # CNY-ledger txn: re-labeling to USD needs the USD→CNY rate
        type=TransactionType.expense, ledger_id=1, user_id=1, account_id=acc.id,
        original_amount=Decimal("100"), currency="HKD",
        exchange_rate=None, base_amount=Decimal("100"), base_currency="CNY",
    )
    db.add(tx)
    db.commit()

    resp = client.put(f"/api/v1/accounts/{acc.id}?user_id=1", json={"default_currency": "USD"})
    assert resp.status_code == 503
    assert "USD" in resp.json()["detail"]
    db.refresh(acc)
    assert acc.default_currency == "HKD"
    db.refresh(tx)
    assert (tx.currency, tx.base_amount) == ("HKD", Decimal("100"))


@pytest.mark.asyncio
async def test_agent_update_currency_cascades(monkeypatch):
    """「把港币钱包的货币改成USD」re-labels the account's old-currency txns."""
    _patch_rates(monkeypatch, cascade_rate=Decimal("7"))
    acc_id, _, ledger_id = _setup()
    expense_id = _add_txn(
        type=TransactionType.expense, ledger_id=ledger_id, account_id=acc_id,
        original_amount=Decimal("100"), currency="HKD",
        exchange_rate=None, base_amount=Decimal("100"), base_currency="CNY",
    )

    state = {
        "text": "把港币钱包的货币改成USD",
        "user_id": _UID,
        "current_ledger_id": ledger_id,
        "current_ledger_currency": "CNY",
        "current_ledger_name": "级联账本",
        "has_any_ledger": True,
        "conversation_history": [],
        "retry_count": 0,
        "preliminary_data": {"name": "港币钱包", "updates": {"currency": "USD"}},
    }
    result = await update_account_node(state)

    assert "货币 HKD→USD" in result["reply"]
    assert "1 笔交易已同步改为 USD" in result["reply"]
    assert _get(Account, acc_id).default_currency == "USD"
    tx = _get(Transaction, expense_id)
    assert tx.currency == "USD"
    assert tx.base_amount == Decimal("700")
