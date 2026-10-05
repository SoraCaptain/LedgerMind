"""_pending TTL — PENDING_INTERRUPT_TTL_MIN wiring.

Regression: the TTL setting existed but was never read, so a stale HITL
question stayed armed forever and hijacked the user's next, unrelated message
(e.g. 「查一下本月汇总」 three days later answered 「金额是多少？」).
Expired entries must be dropped silently; fresh ones still resume.

Runtime e2e — SessionLocal + explicit cleanup (NOT the transactional db
fixture): runtime.chat()'s own SessionLocal sessions would roll back the
fixture's outer transaction mid-test.
"""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction

from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

_RECORD_NO_AMOUNT = (
    '{"intent": "record_transaction", "confidence": 0.9, '
    '"data": {"type": "expense", "category": "饮食", "title": "午餐", "currency": "CNY"}, '
    '"detected_currency": null, "currency_mismatch": false}'
)
_HELP = (
    '{"intent": "help", "confidence": 0.9, "data": {}, '
    '"detected_currency": null, "currency_mismatch": false}'
)


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(
            Transaction.user_id == TEST_USER_ID, Transaction.title == "午餐"
        ).delete(synchronize_session=False)
        db.query(Account).filter(
            Account.user_id == TEST_USER_ID, Account.name == "支付宝TTL"
        ).delete(synchronize_session=False)
        db.query(Category).filter(
            Category.user_id == TEST_USER_ID, Category.name == "饮食TTL"
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _patch_classifier(monkeypatch, payload: str, capture: dict | None = None):
    class _FakeLLM:
        async def ainvoke(self, messages):
            if capture is not None:
                capture.setdefault("prompts", []).append(messages[0]["content"])

            class _Resp:
                content = payload

            return _Resp()

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM(),
    )


def _reset():
    from app.agent.runtime import agent_runtime

    agent_runtime.memory_managers.pop(f"user:{TEST_USER_ID}", None)
    agent_runtime._pending.pop(str(TEST_USER_ID), None)
    return agent_runtime


async def test_expired_pending_is_dropped_and_message_not_hijacked(monkeypatch):
    """An over-TTL pending must not swallow the next, unrelated message."""
    from app.agent.config import settings as agent_settings
    from datetime import datetime, timedelta
    from app.models.chat_message import ChatMessage

    agent_runtime = _reset()
    _cleanup()
    _patch_classifier(monkeypatch, _RECORD_NO_AMOUNT)
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    db = SessionLocal()
    try:
        db.add(ChatMessage(user_id=TEST_USER_ID, session_id=f"user:{TEST_USER_ID}",
                           role="user", content="记个午餐",
                           created_at=datetime.utcnow() - timedelta(days=3)))
        db.commit()
    finally:
        db.close()

    try:
        r1 = await agent_runtime.chat(text="记个午餐", user_id=TEST_USER_ID)
        assert "金额" in r1["reply"]
        assert str(TEST_USER_ID) in agent_runtime._pending

        # age the checkpoint past the TTL without sleeping
        agent_runtime._pending[str(TEST_USER_ID)]["ts"] -= (
            agent_settings.pending_interrupt_ttl_min * 60 + 1
        )

        # next, unrelated message → fresh classify, NOT a resume
        capture: dict = {}
        _patch_classifier(monkeypatch, _HELP, capture)
        r2 = await agent_runtime.chat(text="查一下本月汇总", user_id=TEST_USER_ID)

        assert r2["reply"] != r1["reply"]  # not the stale question again
        # fresh path: prompt carries NO resume context
        assert "正在等待用户回答" not in capture["prompts"][-1]
        # stale entry consumed, nothing left armed
        assert str(TEST_USER_ID) not in agent_runtime._pending
    finally:
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        _cleanup()


async def test_fresh_pending_still_resumes(monkeypatch):
    """Within the TTL the checkpoint works exactly as before."""
    agent_runtime = _reset()
    _cleanup()
    _patch_classifier(monkeypatch, _RECORD_NO_AMOUNT)
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    try:
        await agent_runtime.chat(text="记个午餐", user_id=TEST_USER_ID)
        assert str(TEST_USER_ID) in agent_runtime._pending

        capture: dict = {}
        _patch_classifier(monkeypatch, _HELP, capture)
        await agent_runtime.chat(text="32 支付宝TTL", user_id=TEST_USER_ID)

        # resume path taken: prompt carries the pending-question context
        assert "正在等待用户回答" in capture["prompts"][-1]
    finally:
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        _cleanup()
