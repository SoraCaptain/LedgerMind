"""Signal fallback query_summary is currency-aware.

Regression: the legacy fallback summed base_amount over ALL the user's
ledgers and labeled the total BASE_CURRENCY — but base_amount is booked in
each ledger's own currency, so a HKD ledger + CNY ledger produced a nonsense
sum. It also filtered periods by created_at instead of txn_date.

The handler now delegates to the agent's report_summary_node scoped to the
active ledger: single currency, txn_date periods, off-book payers excluded.

Nodes open their own SessionLocal — seed via SessionLocal + cleanup (NOT the
transactional db fixture).
"""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models.account import Account
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User
from app.routers.signal_webhook import _handle_query_summary

from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

PHONE = "+00000000000"  # seeded test user
_TITLES = ("混币CNY", "混币HKD", "混币日期A", "混币日期B")
_CAT = "混币饮食"
_ACCT = "混币现金"
_HKD_LEDGER = "混币HK账本"


def _month_start() -> datetime:
    return datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _seed_via(db, title: str, amount: Decimal, txn_date: datetime, created_at: datetime,
              currency: str = "CNY", ledger_id: int | None = None):
    """One expense; ledger_id defaults to the user's active ledger."""
    user = db.get(User, TEST_USER_ID)
    cat = db.query(Category).filter(
        Category.user_id == TEST_USER_ID, Category.name == _CAT).first()
    if cat is None:
        cat = Category(user_id=TEST_USER_ID, name=_CAT, type="expense")
        db.add(cat)
        db.flush()
    acct = db.query(Account).filter(
        Account.user_id == TEST_USER_ID, Account.name == _ACCT).first()
    if acct is None:
        acct = Account(user_id=TEST_USER_ID, name=_ACCT, type="cash",
                       default_currency=currency, balance=Decimal("0"))
        db.add(acct)
        db.flush()
    db.add(Transaction(type="expense", user_id=TEST_USER_ID,
                       ledger_id=ledger_id or user.last_ledger_id, category_id=cat.id,
                       account_id=acct.id, original_amount=amount, currency=currency,
                       base_amount=amount, base_currency=currency, title=title,
                       txn_date=txn_date, created_at=created_at))


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(
            Transaction.user_id == TEST_USER_ID, Transaction.title.in_(_TITLES)
        ).delete(synchronize_session=False)
        db.query(Account).filter(
            Account.user_id == TEST_USER_ID, Account.name == _ACCT
        ).delete(synchronize_session=False)
        db.query(Category).filter(
            Category.user_id == TEST_USER_ID, Category.name == _CAT
        ).delete(synchronize_session=False)
        db.query(Ledger).filter(
            Ledger.owner_id == TEST_USER_ID, Ledger.name == _HKD_LEDGER
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


@pytest.fixture()
def replies(monkeypatch):
    sent: list[str] = []

    async def _capture(sender: str, text: str):
        sent.append(text)

    monkeypatch.setattr("app.routers.signal_webhook._send_signal_reply", _capture)
    return sent


async def test_summary_scopes_to_active_ledger_currency(replies):
    """A sibling HKD ledger's spending must not leak into the CNY total."""
    _cleanup()
    try:
        db = SessionLocal()
        try:
            user = db.get(User, TEST_USER_ID)
            hkd = Ledger(owner_id=user.id, name=_HKD_LEDGER, currency="HKD")
            db.add(hkd)
            db.flush()
            in_month = _month_start() + timedelta(hours=1)
            _seed_via(db, "混币CNY", Decimal("137"), in_month, datetime.utcnow())
            _seed_via(db, "混币HKD", Decimal("88"), in_month, datetime.utcnow(),
                      currency="HKD", ledger_id=hkd.id)
            db.commit()
        finally:
            db.close()

        db = SessionLocal()
        try:
            result = await _handle_query_summary({"period": "month"}, PHONE, db)
        finally:
            db.close()

        assert result["status"] == "ok"
        assert len(replies) == 1
        reply = replies[0]
        assert "💸 支出: 137.00 CNY" in reply
        # a scoping regression would relabel the HKD ledger's 88 as CNY
        assert "💸 支出: 225.00 CNY" not in reply
    finally:
        _cleanup()


async def test_summary_filters_period_by_txn_date_not_created_at(replies):
    """「本月」follows txn_date (backdated entries keep their past date), not
    the record-entry timestamp created_at."""
    _cleanup()
    try:
        db = SessionLocal()
        try:
            _seed_via(db, "混币日期A", Decimal("55.5"),
                      _month_start() + timedelta(hours=1),
                      created_at=datetime.utcnow() - timedelta(days=45))
            _seed_via(db, "混币日期B", Decimal("66.6"),
                      _month_start() - timedelta(days=5),
                      created_at=datetime.utcnow())
            db.commit()
        finally:
            db.close()

        db = SessionLocal()
        try:
            await _handle_query_summary({"period": "month"}, PHONE, db)
        finally:
            db.close()

        reply = replies[0]
        assert "💸 支出: 55.50 CNY" in reply       # this-month txn_date, old created_at → in
        assert "💸 支出: 66.60 CNY" not in reply   # created_at filtering would drop A, keep B
        assert "💸 支出: 122.10 CNY" not in reply  # no period bound would sum both
    finally:
        _cleanup()


async def test_summary_without_active_ledger(replies):
    db = SessionLocal()
    user = db.get(User, TEST_USER_ID)
    original = user.last_ledger_id
    try:
        user.last_ledger_id = None
        db.commit()
        await _handle_query_summary({"period": "month"}, PHONE, db)
        assert "还没有活动账本" in replies[0]
    finally:
        user.last_ledger_id = original
        db.commit()
        db.close()
