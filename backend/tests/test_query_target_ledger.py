"""Query ledger targeting — follow-ups keep the report's ledger scope.

Regression (chat 779→781): 「用日元统计九月底到十月初 日币 的开销」 produced
a report on the JPY ledger (target_ledger), then 「其它 包括哪些」 came back as
「最近 1 笔交易：10.0000HKD #158」 — from the ACTIVE ledger, because
query_transactions_node had no ledger targeting and the classifier schema
gave it no target_ledger field to inherit.

Nodes open their own SessionLocal — seed via SessionLocal + cleanup (NOT the
transactional db fixture), mirroring test_report_target_ledger.py.
"""

from datetime import datetime
from decimal import Decimal

import pytest

from app.agent.graphs.nodes.transactions import query_transactions_node
from app.database import SessionLocal
from app.models.account import Account
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User

from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio


def _seed() -> tuple[int, int]:
    """(jpy_ledger_id, active_ledger_id) — a 其它 category and one 其它-expense
    on each of the JPY ledger and the active ledger."""
    db = SessionLocal()
    try:
        active_id = db.get(User, TEST_USER_ID).last_ledger_id
        jpy = Ledger(owner_id=TEST_USER_ID, name="日币Q", currency="JPY")
        db.add(jpy)
        db.flush()
        cat = (
            db.query(Category)
            .filter(Category.user_id == TEST_USER_ID, Category.name == "其它")
            .first()
        )
        if cat is None:  # get-or-create: another test may have left 其它 on this user
            cat = Category(user_id=TEST_USER_ID, name="其它", type="expense")
            db.add(cat)
            db.flush()
        acc_jpy = Account(user_id=TEST_USER_ID, name="Q日元钱包", type="cash",
                          default_currency="JPY")
        acc_hkd = Account(user_id=TEST_USER_ID, name="Q港币钱包", type="cash",
                          default_currency="HKD")
        db.add_all([cat, acc_jpy, acc_hkd])
        db.flush()
        db.add(Transaction(
            type="expense", user_id=TEST_USER_ID, ledger_id=jpy.id, account_id=acc_jpy.id,
            category_id=cat.id, original_amount=Decimal("100"), currency="JPY",
            base_amount=Decimal("100"), base_currency="JPY",
            title="Q祈福", txn_date=datetime(2026, 9, 27),
        ))
        db.add(Transaction(
            type="expense", user_id=TEST_USER_ID, ledger_id=active_id, account_id=acc_hkd.id,
            category_id=cat.id, original_amount=Decimal("10"), currency="HKD",
            base_amount=Decimal("10"), base_currency="HKD",
            title="Q港币杂费", txn_date=datetime(2026, 10, 5),
        ))
        db.commit()
        db.refresh(jpy)
        return jpy.id, active_id
    finally:
        db.close()


def _cleanup(jpy_ledger_id: int):
    db = SessionLocal()
    try:
        db.query(Transaction).filter(
            Transaction.title.in_(("Q祈福", "Q港币杂费"))
        ).delete(synchronize_session=False)
        db.query(Account).filter(
            Account.name.in_(("Q日元钱包", "Q港币钱包"))
        ).delete(synchronize_session=False)
        db.query(Category).filter(Category.user_id == TEST_USER_ID,
                                  Category.name == "其它").delete(synchronize_session=False)
        db.query(Ledger).filter(Ledger.id == jpy_ledger_id).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _state(data: dict) -> dict:
    db = SessionLocal()
    try:
        user = db.get(User, TEST_USER_ID)
        active = db.get(Ledger, user.last_ledger_id)
        return {
            "text": "其它包括哪些", "user_id": TEST_USER_ID,
            "current_ledger_id": active.id,
            "current_ledger_currency": active.currency,
            "current_ledger_name": active.name,
            "preliminary_data": data,
        }
    finally:
        db.close()


@pytest.fixture
def seeded():
    ids = _seed()
    yield ids
    _cleanup(ids[0])


async def test_followup_query_keeps_report_ledger(seeded):
    jpy_id, _active_id = seeded
    out = await query_transactions_node(_state(
        {"category": "其它", "type": "expense", "target_ledger": "日币Q"}
    ))
    reply = out["reply"]
    assert "Q祈福" in reply
    assert "Q港币杂费" not in reply
    # the scope is visible — a wrong-ledger answer is exactly the bug class
    assert "账本 日币Q" in reply


async def test_query_without_target_uses_active_ledger(seeded):
    _jpy_id, active_id = seeded
    out = await query_transactions_node(_state({"category": "其它", "type": "expense"}))
    assert "Q港币杂费" in out["reply"]
    assert "Q祈福" not in out["reply"]


async def test_unknown_target_lists_available_ledgers(seeded):
    out = await query_transactions_node(_state(
        {"category": "其它", "target_ledger": "不存在的账本"}
    ))
    assert "没找到叫「不存在的账本」的账本" in out["reply"]
