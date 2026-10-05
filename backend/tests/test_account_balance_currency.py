"""Account balance must be denominated in the account's own currency.

Regression: transaction_flows used to SUM ``base_amount`` (the ledger's
currency) and add it to ``accounts.balance`` (the account's currency). For a
JPY account in a CNY ledger, a ¥48-CNY base_amount was subtracted as if it
were 48 JPY. Flows now convert per txn into the account currency.
"""

from decimal import Decimal

import pytest

import app.services.account_balance as ab
from app.database import SessionLocal
from app.models.account import Account
from app.models.category import Category, CategoryType
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType
from app.models.user import User
from app.services.account_balance import current_balance, transaction_flows

_UID = 779  # dedicated user; cleaned up in _cleanup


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


def _setup(currency: str, opening: str):
    """Create user + account (in `currency`) + a CNY ledger. Returns (account, ledger)."""
    _cleanup()
    db = SessionLocal()
    try:
        db.add(User(id=_UID, phone="+77900000000"))
        db.flush()
        acc = Account(user_id=_UID, name="跨境钱包", type="cash",
                      default_currency=currency, balance=Decimal(opening))
        led = Ledger(owner_id=_UID, name="跨境账本", currency="CNY")
        db.add_all([acc, led])
        db.commit()
        db.refresh(acc)
        db.refresh(led)
        return acc, led
    finally:
        db.close()


def _add_txn(ledger_id: int, **kw) -> None:
    db = SessionLocal()
    try:
        db.add(Transaction(user_id=_UID, ledger_id=ledger_id, **kw))
        db.commit()
    finally:
        db.close()


def _get_account(acc_id: int) -> Account:
    db = SessionLocal()
    try:
        return db.get(Account, acc_id)
    finally:
        db.close()


async def test_flow_uses_original_amount_when_txn_currency_is_account_currency():
    """JPY account, JPY expense in a CNY ledger: subtract 1000 JPY, not 48."""
    acc, led = _setup("JPY", "5000")
    _add_txn(led.id, type=TransactionType.expense, account_id=acc.id,
             original_amount=Decimal("1000"), currency="JPY",
             exchange_rate=Decimal("0.048"), base_amount=Decimal("48"), base_currency="CNY")
    try:
        acc = _get_account(acc.id)
        assert transaction_flows(SessionLocal(), acc) == Decimal("-1000")
        assert current_balance(SessionLocal(), acc) == Decimal("4000")
    finally:
        _cleanup()


async def test_flow_uses_base_amount_when_ledger_currency_is_account_currency():
    """CNY account in a CNY ledger (currencies all equal) — unchanged behavior."""
    acc, led = _setup("CNY", "100")
    _add_txn(led.id, type=TransactionType.expense, account_id=acc.id,
             original_amount=Decimal("30"), currency="CNY",
             exchange_rate=None, base_amount=Decimal("30"), base_currency="CNY")
    try:
        acc = _get_account(acc.id)
        assert transaction_flows(SessionLocal(), acc) == Decimal("-30")
        assert current_balance(SessionLocal(), acc) == Decimal("70")
    finally:
        _cleanup()


async def test_flow_converts_via_rate_when_neither_currency_matches(monkeypatch):
    """USD txn (CNY ledger) on a JPY account: CNY base_amount × rate(CNY→JPY)."""
    acc, led = _setup("JPY", "0")
    _add_txn(led.id, type=TransactionType.expense, account_id=acc.id,
             original_amount=Decimal("7"), currency="USD",
             exchange_rate=Decimal("7.1"), base_amount=Decimal("49.7"), base_currency="CNY")
    monkeypatch.setattr(ab, "get_rate", lambda f, t: 20.0)  # 1 CNY = 20 JPY
    try:
        acc = _get_account(acc.id)
        assert transaction_flows(SessionLocal(), acc) == Decimal("-994.0000")
    finally:
        _cleanup()


async def test_flow_raises_when_rate_unavailable(monkeypatch):
    acc, led = _setup("JPY", "0")
    _add_txn(led.id, type=TransactionType.expense, account_id=acc.id,
             original_amount=Decimal("7"), currency="USD",
             exchange_rate=Decimal("7.1"), base_amount=Decimal("49.7"), base_currency="CNY")
    monkeypatch.setattr(ab, "get_rate", lambda f, t: None)
    try:
        acc = _get_account(acc.id)
        with pytest.raises(ValueError, match="CNY→JPY"):
            transaction_flows(SessionLocal(), acc)
    finally:
        _cleanup()


async def test_transfer_counts_each_side_in_its_own_currency():
    """JPY → CNY transfer: the payer loses original_amount (JPY); the CNY
    destination gains base_amount (CNY)."""
    acc, led = _setup("JPY", "8000")
    db = SessionLocal()
    try:
        cny_acc = Account(user_id=_UID, name="人民币钱包", type="cash",
                          default_currency="CNY", balance=Decimal("0"))
        db.add(cny_acc)
        db.commit()
        db.refresh(cny_acc)
        cny_id = cny_acc.id
    finally:
        db.close()
    _add_txn(led.id, type=TransactionType.transfer, account_id=acc.id, to_account_id=cny_id,
             original_amount=Decimal("1000"), currency="JPY",
             exchange_rate=Decimal("0.048"), base_amount=Decimal("48"), base_currency="CNY")
    try:
        db = SessionLocal()
        jpy = db.get(Account, acc.id)
        cny = db.get(Account, cny_id)
        assert current_balance(db, jpy) == Decimal("7000")
        assert current_balance(db, cny) == Decimal("48")
        db.close()
    finally:
        _cleanup()


async def test_ledger_filter_keeps_adjustments_in_account_currency():
    """Ledger-scoped flows: ledger txns filtered, account-scoped adjustments kept."""
    acc, led = _setup("JPY", "0")
    db = SessionLocal()
    try:
        cat = Category(user_id=_UID, name="调整-779", type=CategoryType.adjustment)
        db.add(cat)
        db.flush()
        other = Ledger(owner_id=_UID, name="别的账本", currency="CNY")
        db.add(other)
        db.flush()
        db.add_all([
            Transaction(type=TransactionType.income, user_id=_UID, ledger_id=led.id,
                        account_id=acc.id, original_amount=Decimal("300"), currency="JPY",
                        exchange_rate=None, base_amount=Decimal("300"), base_currency="JPY"),
            Transaction(type=TransactionType.income, user_id=_UID, ledger_id=other.id,
                        account_id=acc.id, original_amount=Decimal("999"), currency="JPY",
                        exchange_rate=None, base_amount=Decimal("999"), base_currency="JPY"),
            Transaction(type=TransactionType.adjustment, user_id=_UID, ledger_id=None,
                        category_id=cat.id, account_id=acc.id,
                        original_amount=Decimal("50"), currency="JPY",
                        exchange_rate=None, base_amount=Decimal("50"), base_currency="JPY"),
        ])
        db.commit()
    finally:
        db.close()
    try:
        db = SessionLocal()
        acc = db.get(Account, acc.id)
        # only led's income (+300) + the ledger-less adjustment (+50)
        assert transaction_flows(db, acc, ledger_id=led.id) == Decimal("350")
        db.close()
    finally:
        _cleanup()


async def test_transfer_to_amount_needs_no_rate_fetch():
    """A recorded destination amount (to_amount) is exact: the inbound side
    must use it directly instead of converting via a (possibly unavailable)
    live rate."""
    acc, led = _setup("JPY", "8000")
    db = SessionLocal()
    try:
        usd_acc = Account(user_id=_UID, name="美元钱包", type="cash",
                          default_currency="USD", balance=Decimal("0"))
        db.add(usd_acc)
        db.commit()
        db.refresh(usd_acc)
        usd_id = usd_acc.id
    finally:
        db.close()
    _add_txn(led.id, type=TransactionType.transfer, account_id=acc.id, to_account_id=usd_id,
             original_amount=Decimal("1000"), currency="JPY",
             exchange_rate=Decimal("0.048"), base_amount=Decimal("48"), base_currency="CNY",
             to_amount=Decimal("6.5"), to_currency="USD")
    # dead rate source: neither side may need a fetch
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(ab, "get_rate", lambda f, t: None)
    try:
        db = SessionLocal()
        jpy = db.get(Account, acc.id)
        usd = db.get(Account, usd_id)
        assert current_balance(db, jpy) == Decimal("7000")
        assert current_balance(db, usd) == Decimal("6.5")
        db.close()
    finally:
        monkeypatch.undo()
        _cleanup()
