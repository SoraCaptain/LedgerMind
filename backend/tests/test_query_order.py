"""Amount-ranked queries — 「消费最高的两笔」 must rank by amount, not recency.

Regression (chat 895→896): 「消费最高的两笔是？」 came back as 「最近 2 笔交易」
— date-ordered rows (and HKD/CNY raw amounts mixed). query_transactions had no
amount ordering, the extractor had no order slot, and the node header was
hardcoded 「最近 N 笔」. Ranking uses base_amount (ledger currency): original
amounts across currencies are not comparable; type=expense must filter out
large income rows.

Nodes open their own SessionLocal — seed via SessionLocal + cleanup (NOT the
transactional db fixture), mirroring test_query_target_ledger.py.
"""

from datetime import datetime
from decimal import Decimal

import json

import pytest

from app.agent.graphs.nodes.transactions import query_transactions_node
from app.agent.tools.transactions_tools import query_transactions
from app.database import SessionLocal
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User

from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

_TITLES = ("排序住宿", "排序高铁", "排序流量卡", "排序工资")


def _seed() -> int:
    db = SessionLocal()
    try:
        active_id = db.get(User, TEST_USER_ID).last_ledger_id
        base_cur = db.get(Ledger, active_id).currency
        acc = Account(user_id=TEST_USER_ID, name="排序钱包", type="cash",
                      default_currency=base_cur)
        db.add(acc)
        db.flush()
        # base_amount is the ledger-currency comparable value: 住宿 4484 > 高铁 2500 > 流量卡 220
        db.add(Transaction(
            type="expense", user_id=TEST_USER_ID, ledger_id=active_id, account_id=acc.id,
            original_amount=Decimal("1121"), currency="HKD",
            base_amount=Decimal("4484"), base_currency=base_cur,
            title="排序住宿", txn_date=datetime(2026, 10, 1),
        ))
        db.add(Transaction(
            type="expense", user_id=TEST_USER_ID, ledger_id=active_id, account_id=acc.id,
            original_amount=Decimal("2500"), currency="TWD",
            base_amount=Decimal("2500"), base_currency=base_cur,
            title="排序高铁", txn_date=datetime(2026, 10, 2),
        ))
        # smallest expense but newest — must NOT lead the recency-blind ranking
        db.add(Transaction(
            type="expense", user_id=TEST_USER_ID, ledger_id=active_id, account_id=acc.id,
            original_amount=Decimal("220"), currency=base_cur,
            base_amount=Decimal("220"), base_currency=base_cur,
            title="排序流量卡", txn_date=datetime(2026, 10, 8),
        ))
        # huge income would top any unfiltered ranking
        db.add(Transaction(
            type="income", user_id=TEST_USER_ID, ledger_id=active_id, account_id=acc.id,
            original_amount=Decimal("99999"), currency=base_cur,
            base_amount=Decimal("99999"), base_currency=base_cur,
            title="排序工资", txn_date=datetime(2026, 10, 9),
        ))
        db.commit()
        return active_id
    finally:
        db.close()


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(Transaction.title.in_(_TITLES)).delete(
            synchronize_session=False)
        db.query(Account).filter(Account.name == "排序钱包").delete(
            synchronize_session=False)
        db.commit()
    finally:
        db.close()


@pytest.fixture
def seeded():
    active_id = _seed()
    yield active_id
    _cleanup()


def _state(data: dict) -> dict:
    db = SessionLocal()
    try:
        user = db.get(User, TEST_USER_ID)
        active = db.get(Ledger, user.last_ledger_id)
        return {
            "text": "消费最高的两笔", "user_id": TEST_USER_ID,
            "current_ledger_id": active.id,
            "current_ledger_currency": active.currency,
            "current_ledger_name": active.name,
            "preliminary_data": data,
        }
    finally:
        db.close()


async def test_amount_desc_ranks_by_base_not_recency(seeded):
    out = await query_transactions_node(_state(
        {"order": "amount_desc", "limit": 2, "type": "expense"}))
    reply = out["reply"]
    assert "金额最高 2 笔" in reply
    assert reply.index("排序住宿") < reply.index("排序高铁")  # 4484 > 2500
    assert "排序流量卡" not in reply  # newest-but-smallest must not ride recency in
    assert "排序工资" not in reply    # income excluded from 消费 ranking
    assert "≈ 4484" in reply          # cross-currency row discloses the comparable base


async def test_amount_asc_ranks_smallest_first(seeded):
    out = await query_transactions_node(_state(
        {"order": "amount_asc", "limit": 2, "type": "expense"}))
    reply = out["reply"]
    assert "金额最低 2 笔" in reply
    assert reply.index("排序流量卡") < reply.index("排序高铁")  # 220 < 2500
    assert "排序住宿" not in reply


async def test_no_order_keeps_recency(seeded):
    out = await query_transactions_node(_state({"limit": 10}))
    reply = out["reply"]
    assert "最近" in reply
    assert reply.index("排序工资") < reply.index("排序流量卡")  # newest first, unchanged


async def test_tool_orders_by_base_amount(seeded):
    r = json.loads(query_transactions.invoke({
        "ledger_id": seeded, "tx_type": "expense", "order_by": "amount_desc"}))
    assert [Decimal(t["base_amount"]) for t in r] == sorted(
        (Decimal(t["base_amount"]) for t in r), reverse=True)
    assert r[0]["title"] == "排序住宿"


async def test_tool_rejects_unknown_order(seeded):
    r = json.loads(query_transactions.invoke({
        "ledger_id": seeded, "order_by": "size"}))
    assert isinstance(r, dict) and "error" in r


async def test_node_rejects_unknown_order(seeded):
    out = await query_transactions_node(_state({"order": "size"}))
    assert out["reply"].startswith("查询失败")


async def test_blank_order_falls_back_to_recency(seeded):
    out = await query_transactions_node(_state({"order": "  "}))
    assert "最近" in out["reply"]
