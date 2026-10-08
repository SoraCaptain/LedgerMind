"""未分类 bucket + follow-up ledger-scope inheritance.

Regression (chat 783→788): a JPY-ledger period report showed 其它 974.99 HKD
because NULL-category txns (#152 ドン.キホーテ 19,457 JPY) were lumped into
「其它」(t.category.name if t.category else "其它"); the follow-up query
「其它包括哪些」filters by real category and saw only 200 JPY — report and
query disagreed. NULL now displays as「未分类」everywhere and is queryable;
follow-ups inherit the previous report's ledger scope deterministically
(SessionMemory freshness window) instead of relying on the classifier
re-extracting target_ledger from the reply text.

Nodes open their own SessionLocal — seed via SessionLocal + cleanup (NOT the
transactional db fixture), mirroring test_report_target_ledger.py.
"""

from datetime import datetime
from decimal import Decimal

import pytest

from app.agent.graphs.nodes.reports import report_period_node
from app.agent.graphs.nodes.transactions import query_transactions_node
from app.agent.memory.session_memory import SessionMemory
from app.database import SessionLocal
from app.models.account import Account
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User

from tests.conftest import TEST_USER_ID

_WINDOW = ("2026-09-20", "2026-10-10")
_TXN_TITLES = ("UCL祈福", "UCLドン・キホーテ", "UCL港币其它")


def _seed(user_id: int, phone: str) -> tuple[int, int, bool, bool]:
    """(jpy_ledger_id, active_ledger_id, created_active, created_other_cat) —
    JPY ledger with one real-其它 txn and one NULL-category txn inside the
    window; active ledger with one 其它 txn that must never leak into the JPY
    ledger's numbers."""
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        created_active = False
        if user is None:
            user = User(phone=phone, name="UCL用户")
            db.add(user)
            db.flush()
        active_id = user.last_ledger_id
        if active_id is None:
            active = Ledger(owner_id=user_id, name="UCL港币日常", currency="HKD")
            db.add(active)
            db.flush()
            user.last_ledger_id = active.id
            active_id = active.id
            created_active = True
        jpy = Ledger(owner_id=user_id, name="日币UCL", currency="JPY")
        cat_other = (
            db.query(Category)
            .filter(Category.user_id == user_id, Category.name == "其它")
            .first()
        )
        created_other_cat = cat_other is None
        if created_other_cat:
            cat_other = Category(user_id=user_id, name="其它", type="expense")
            db.add(cat_other)
        db.add(jpy)
        db.flush()
        acc_jpy = Account(user_id=user_id, name="UCL日元钱包", type="cash",
                          default_currency="JPY")
        acc_hkd = Account(user_id=user_id, name="UCL港币钱包", type="cash",
                          default_currency="HKD")
        db.add_all([acc_jpy, acc_hkd])
        db.flush()
        db.add_all([
            Transaction(  # real 其它 in the JPY ledger
                type="expense", user_id=user_id, ledger_id=jpy.id,
                account_id=acc_jpy.id, category_id=cat_other.id,
                original_amount=Decimal("100"), currency="JPY",
                base_amount=Decimal("100"), base_currency="JPY",
                title="UCL祈福", txn_date=datetime(2026, 10, 1),
            ),
            Transaction(  # NULL category in the JPY ledger — the 974.99 culprit
                type="expense", user_id=user_id, ledger_id=jpy.id,
                account_id=acc_jpy.id, category_id=None,
                original_amount=Decimal("19457"), currency="JPY",
                base_amount=Decimal("19457"), base_currency="JPY",
                title="UCLドン・キホーテ", txn_date=datetime(2026, 10, 1),
            ),
            Transaction(  # active-ledger 其它 — must not leak into JPY scope
                type="expense", user_id=user_id, ledger_id=active_id,
                account_id=acc_hkd.id, category_id=cat_other.id,
                original_amount=Decimal("10"), currency="HKD",
                base_amount=Decimal("10"), base_currency="HKD",
                title="UCL港币其它", txn_date=datetime(2026, 10, 1),
            ),
        ])
        db.commit()
        db.refresh(jpy)
        return jpy.id, active_id, created_active, created_other_cat
    finally:
        db.close()


def _cleanup(user_id: int, jpy_ledger_id: int, drop_user: bool,
             active_ledger_id: int | None = None,
             drop_other_cat: bool = False):
    from app.models.chat_message import ChatMessage

    db = SessionLocal()
    try:
        if drop_user:
            db.query(ChatMessage).filter(ChatMessage.user_id == user_id).delete(
                synchronize_session=False)
        db.query(Transaction).filter(
            Transaction.title.in_(_TXN_TITLES)
        ).delete(synchronize_session=False)
        db.query(Account).filter(
            Account.name.in_(("UCL日元钱包", "UCL港币钱包"))
        ).delete(synchronize_session=False)
        db.query(Ledger).filter(Ledger.id == jpy_ledger_id).delete(
            synchronize_session=False)
        if drop_other_cat:
            db.query(Category).filter(
                Category.user_id == user_id, Category.name == "其它"
            ).delete(synchronize_session=False)
        if drop_user:
            if active_ledger_id is not None:
                db.query(Ledger).filter(Ledger.id == active_ledger_id).delete(
                    synchronize_session=False)
            db.query(Category).filter(Category.user_id == user_id).delete(
                synchronize_session=False)
            db.query(User).filter(User.id == user_id).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _report_state(user_id: int, active_id: int, data: dict, **extra) -> dict:
    return {
        "text": "报告", "user_id": user_id,
        "current_ledger_id": active_id,
        "current_ledger_currency": "HKD",
        "current_ledger_name": "active",
        "preliminary_data": data,
        **extra,
    }


def _custom(**extra) -> dict:
    return {"type": "custom", "start_date": _WINDOW[0], "end_date": _WINDOW[1], **extra}


@pytest.mark.asyncio
async def test_report_null_category_is_own_uncategorized_line():
    """19,457 JPY NULL-cat txn must appear as 未分类, not inflate 其它 —
    the old merged line read 其它: 19,557.00 JPY."""
    jpy_id, active_id, _ca, _co = _seed(TEST_USER_ID, "+00000000001")
    try:
        result = await report_period_node(_report_state(
            TEST_USER_ID, active_id, _custom(target_ledger="日币UCL")))
        reply = result["reply"]
        assert "未分类: 19,457.00 JPY" in reply
        assert "其它: 100.00 JPY" in reply
        assert "其它: 19,557" not in reply  # merged NULL+其它 bucket must be gone
        # the report publishes its ledger for follow-up scope inheritance
        assert result["report_ledger"] == {
            "id": jpy_id, "name": "日币UCL", "currency": "JPY"}
    finally:
        _cleanup(TEST_USER_ID, jpy_id, drop_user=False, drop_other_cat=_co)


@pytest.mark.asyncio
async def test_query_uncategorized_matches_null_category_only():
    jpy_id, active_id, _ca, _co = _seed(TEST_USER_ID, "+00000000001")
    try:
        reply = (await query_transactions_node({
            "text": "未分类包括哪些", "user_id": TEST_USER_ID,
            "current_ledger_id": jpy_id,
            "preliminary_data": {"category": "未分类", "limit": 10},
        }))["reply"]
        assert "UCLドン・キホーテ" in reply
        assert "UCL祈福" not in reply and "UCL港币其它" not in reply
    finally:
        _cleanup(TEST_USER_ID, jpy_id, drop_user=False, drop_other_cat=_co)


@pytest.mark.asyncio
async def test_query_other_excludes_null_category():
    """「其它包括哪些」answers only the real 其它 category — the NULL txn
    answering here was the other half of the 974.99 confusion."""
    jpy_id, active_id, _ca, _co = _seed(TEST_USER_ID, "+00000000001")
    try:
        reply = (await query_transactions_node({
            "text": "其它包括哪些", "user_id": TEST_USER_ID,
            "current_ledger_id": jpy_id,
            "preliminary_data": {"category": "其它", "limit": 10},
        }))["reply"]
        assert "UCL祈福" in reply
        assert "UCLドン・キホーテ" not in reply
    finally:
        _cleanup(TEST_USER_ID, jpy_id, drop_user=False, drop_other_cat=_co)


@pytest.mark.asyncio
async def test_report_without_target_inherits_last_report_ledger():
    """「那上周呢」after a targeted report keeps that report's ledger."""
    jpy_id, active_id, _ca, _co = _seed(TEST_USER_ID, "+00000000001")
    try:
        reply = (await report_period_node(_report_state(
            TEST_USER_ID, active_id, _custom(),
            last_report_ledger={"id": jpy_id, "name": "日币UCL", "currency": "JPY"},
        )))["reply"]
        assert "（日币UCL 账本）" in reply
        assert "19,457.00 JPY" in reply
    finally:
        _cleanup(TEST_USER_ID, jpy_id, drop_user=False, drop_other_cat=_co)


@pytest.mark.asyncio
async def test_query_without_target_inherits_last_report_ledger():
    jpy_id, active_id, _ca, _co = _seed(TEST_USER_ID, "+00000000001")
    try:
        reply = (await query_transactions_node({
            "text": "未分类包括哪些", "user_id": TEST_USER_ID,
            "current_ledger_id": active_id,
            "last_report_ledger": {"id": jpy_id, "name": "日币UCL", "currency": "JPY"},
            "preliminary_data": {"category": "未分类", "limit": 10},
        }))["reply"]
        assert "账本 日币UCL" in reply  # scope labeled, not silently switched
        assert "UCLドン・キホーテ" in reply
        assert "UCL港币其它" not in reply  # active-ledger row must not leak in
    finally:
        _cleanup(TEST_USER_ID, jpy_id, drop_user=False, drop_other_cat=_co)


def test_session_memory_report_ledger_freshness():
    mem = SessionMemory()
    assert mem.fresh_last_report_ledger() is None  # no report yet
    mem.add_message("user", "出报告")
    mem.add_message("assistant", "📊 报告")
    mem.set_last_report_ledger({"id": 8, "name": "日币", "currency": "JPY"})
    assert mem.fresh_last_report_ledger() is None  # report reply, no follow-up yet
    mem.add_message("user", "未分类包括哪些")
    assert mem.fresh_last_report_ledger() == {"id": 8, "name": "日币", "currency": "JPY"}
    mem.add_message("assistant", "明细")
    assert mem.fresh_last_report_ledger() is None  # aged out after one turn


@pytest.mark.asyncio
async def test_chat_report_then_followup_query_inherits_scope(monkeypatch):
    """Full runtime flow: report on a named ledger → immediate follow-up query
    inherits that ledger without the classifier naming it in target_ledger."""
    from app.agent.runtime import agent_runtime

    uid = 88802
    jpy_id, active_id, created_active, _co2 = _seed(uid, "+88880002")
    agent_runtime._pending.pop(str(uid), None)
    try:
        def _patch(payload: str):
            class _L:
                async def ainvoke(self, messages):
                    class _R:
                        content = payload
                    return _R()

            monkeypatch.setattr(
                "app.agent.graphs.classifier.get_text_llm",
                lambda temperature=0.0: _L(),
            )

        if agent_runtime.app is None:
            await agent_runtime.initialize()

        _patch(
            '{"intent": "report_period", "confidence": 0.9, "data": '
            '{"type": "custom", "start_date": "2026-09-20", "end_date": "2026-10-10", '
            '"target_ledger": "日币UCL"}, '
            '"detected_currency": null, "currency_mismatch": false}'
        )
        r1 = await agent_runtime.chat(text="日币UCL账本九月底到十月初的报告", user_id=uid)
        assert "（日币UCL 账本）" in r1["reply"]
        assert "未分类: 19,457.00 JPY" in r1["reply"]

        # no target_ledger — inheritance must come from session memory
        _patch(
            '{"intent": "query_transactions", "confidence": 0.9, "data": '
            '{"limit": 10, "category": "未分类"}, '
            '"detected_currency": null, "currency_mismatch": false}'
        )
        r2 = await agent_runtime.chat(text="未分类包括哪些", user_id=uid)
        assert "账本 日币UCL" in r2["reply"]
        assert "UCLドン・キホーテ" in r2["reply"]
        assert "UCL港币其它" not in r2["reply"]
    finally:
        _cleanup(uid, jpy_id, drop_user=True,
                 active_ledger_id=active_id if created_active else None)
