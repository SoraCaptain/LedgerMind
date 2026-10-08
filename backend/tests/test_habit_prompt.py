"""Habit-context prompt injection — long-term habits reach the classifier.

Regression: the habit line (build_habit_context) must (a) render from history,
(b) reach the classifier's system prompt via graph state, and (c) survive
HITL saved-state rebuilds so resume rounds keep the defaults available.
"""

from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction

from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

RECORD_NO_AMOUNT = (
    '{"intent": "record_transaction", "confidence": 0.9, '
    '"data": {"type": "expense", "category": "饮食", "title": "午餐"}, '
    '"detected_currency": null, "currency_mismatch": false}'
)


@pytest.fixture(autouse=True)
def _clear_groups_cache():
    from app.services import suggestions as suggestions_mod

    suggestions_mod._groups_cache.clear()
    yield
    suggestions_mod._groups_cache.clear()


def _seed_habits(db, *, uid=TEST_USER_ID, count=3):
    """午餐→饮食/支付宝 ×count on the seeded active ledger (id from user)."""
    from datetime import datetime, timedelta

    from app.models.user import User

    ledger_id = db.get(User, uid).last_ledger_id
    cat = Category(user_id=uid, name="饮食", type="expense")
    acct = Account(user_id=uid, name="支付宝", type="alipay",
                   default_currency="CNY", balance=Decimal("0"))
    db.add_all([cat, acct])
    db.flush()
    base = datetime.utcnow()
    for i in range(count):
        db.add(Transaction(
            type="expense", user_id=uid, ledger_id=ledger_id,
            category_id=cat.id, account_id=acct.id,
            original_amount=Decimal("32"), currency="CNY",
            base_amount=Decimal("32"), base_currency="CNY",
            title="午餐", txn_date=base - timedelta(days=i),
        ))
    db.commit()
    return ledger_id


async def test_build_habit_context_line_format(client, db):
    from app.services.suggestions import build_habit_context
    from app.models.user import User

    _seed_habits(db)
    line = build_habit_context(db, db.get(User, TEST_USER_ID))
    assert line == "午餐→饮食/支付宝/约32 CNY"


async def test_build_habit_context_empty_without_history(client, db):
    from app.services.suggestions import build_habit_context
    from app.models.user import User

    assert build_habit_context(db, db.get(User, TEST_USER_ID)) == ""


RECORD_EMPTY_DATA = (
    '{"intent": "record_transaction", "confidence": 0.9, "data": {}}'
)


class _RouterLLM:
    async def ainvoke(self, messages):
        class _Resp:
            content = RECORD_EMPTY_DATA

        return _Resp()


async def test_habit_line_reaches_record_extractor(monkeypatch, db):
    """The record extractor (not the router) must receive state.habit_context."""
    from app.agent.graphs.classifier import intent_classifier_node

    captured = {}

    class _ExtractorLLM:
        async def ainvoke(self, messages):
            captured["system"] = messages[0]["content"]

            class _Resp:
                content = '{"type": "expense", "amount": null}'

            return _Resp()

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _RouterLLM(),
    )
    monkeypatch.setattr(
        "app.agent.graphs.extractors.get_text_llm",
        lambda temperature=0.0: _ExtractorLLM(),
    )

    await intent_classifier_node({
        "text": "记个午餐",
        "user_id": TEST_USER_ID,
        "current_ledger_id": 1,
        "current_ledger_name": "TestLedger",
        "current_ledger_currency": "CNY",
        "conversation_history": [],
        "habit_context": "午餐→饮食/支付宝/约32 CNY",
    })

    assert "用户习惯：午餐→饮食/支付宝/约32 CNY" in captured["system"]
    assert "绝不默认" in captured["system"]


async def test_runtime_threads_habit_context_through_hitl(monkeypatch, db):
    """Full chat() flow: habit line reaches the prompt, and the HITL
    saved_state keeps it so resume rounds still see the defaults."""
    from app.agent.runtime import agent_runtime
    from app.services import suggestions as suggestions_mod

    _seed_habits(db)
    suggestions_mod._groups_cache.clear()

    captured = {}

    class _ExtractorLLM:
        async def ainvoke(self, messages):
            captured.setdefault("prompts", []).append(messages[0]["content"])

            class _Resp:
                content = '{"type": "expense", "amount": null}'

            return _Resp()

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _RouterLLM(),
    )
    monkeypatch.setattr(
        "app.agent.graphs.extractors.get_text_llm",
        lambda temperature=0.0: _ExtractorLLM(),
    )
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    uid = TEST_USER_ID
    agent_runtime.memory_managers.pop(f"user:{uid}", None)
    agent_runtime._pending.pop(str(uid), None)
    try:
        r1 = await agent_runtime.chat(text="记个午餐", user_id=uid)
        # amount missing → HITL interrupt
        assert r1.get("pending") is True or agent_runtime._pending.get(str(uid))
        assert "午餐→饮食/支付宝/约32 CNY" in captured["prompts"][-1]
        assert agent_runtime._pending[str(uid)]["state"].get("habit_context") == \
            "午餐→饮食/支付宝/约32 CNY"

        # resume round: user's answer still classifies without amount → the
        # rebuilt saved_state must retain the habit line
        r2 = await agent_runtime.chat(text="就这些", user_id=uid)
        assert agent_runtime._pending[str(uid)] is not None or r2.get("reply")
        assert agent_runtime._pending[str(uid)]["state"].get("habit_context") == \
            "午餐→饮食/支付宝/约32 CNY"
    finally:
        agent_runtime._pending.pop(str(uid), None)
        suggestions_mod._groups_cache.clear()
