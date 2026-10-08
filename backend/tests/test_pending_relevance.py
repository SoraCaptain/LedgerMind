"""Pending-question relevance gating (answers_pending).

Regression: within the TTL, an UNRELATED message used to be force-fed the
resume framing ("很可能是对该追问的回答") and merge_resume_fields used the
stale hitl_data as base — the new message's fields got contaminated by the
abandoned flow. The classifier now outputs answers_pending; False drops
hitl_data at every merge point.

Runtime e2e — SessionLocal + explicit cleanup (runtime's own SessionLocal
sessions would roll back a db-fixture outer transaction mid-test).
"""

import json
from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.models.user import User

from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

_ROUND1_NO_AMOUNT = (
    '{"intent": "record_transaction", "confidence": 0.9, '
    '"data": {"type": "expense", "category": "饮食", "title": "午餐", "currency": "CNY"}, '
    '"detected_currency": null, "currency_mismatch": false}'
)
# unrelated follow-up: a COMPLETE new record of its own, no category — a
# contaminated merge would drag 饮食 in from the abandoned flow
_ROUND2_UNRELATED = (
    '{"intent": "record_transaction", "confidence": 0.9, "answers_pending": false, '
    '"data": {"type": "expense", "amount": 8, "title": "地铁REL", '
    '"account": "八达通REL", "currency": "CNY"}, '
    '"detected_currency": null, "currency_mismatch": false}'
)
# related answer: only the asked-for field; defaults to answers_pending=true
_ROUND2_RELATED = (
    '{"intent": "record_transaction", "confidence": 0.9, '
    '"data": {"amount": 32, "account": "支付宝REL"}, '
    '"detected_currency": null, "currency_mismatch": false}'
)


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(
            Transaction.user_id == TEST_USER_ID,
            Transaction.title.in_(("午餐REL", "地铁REL")),
        ).delete(synchronize_session=False)
        db.query(Account).filter(
            Account.user_id == TEST_USER_ID,
            Account.name.in_(("支付宝REL", "八达通REL")),
        ).delete(synchronize_session=False)
        db.query(Category).filter(
            Category.user_id == TEST_USER_ID, Category.name == "饮食REL"
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _seed():
    db = SessionLocal()
    try:
        cat = Category(user_id=TEST_USER_ID, name="饮食REL", type="expense")
        alipay = Account(user_id=TEST_USER_ID, name="支付宝REL", type="alipay",
                         default_currency="CNY", balance=Decimal("0"))
        octopus = Account(user_id=TEST_USER_ID, name="八达通REL", type="debit_card",
                          default_currency="CNY", balance=Decimal("0"))
        db.add_all([cat, alipay, octopus])
        db.commit()
    finally:
        db.close()


def _patch_classifier(monkeypatch, payload: str, capture: dict | None = None):
    class _FakeLLM:
        def __init__(self, content: str):
            self.content = content

        async def ainvoke(self, messages):
            if capture is not None:
                capture.setdefault("prompts", []).append(messages[0]["content"])

            class _Resp:
                content = self.content

            return _Resp()

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM(payload),
    )
    # record resume-merge is the extractor's job now — feed it the canned data
    flat = json.dumps(json.loads(payload).get("data") or {}, ensure_ascii=False)
    monkeypatch.setattr(
        "app.agent.graphs.extractors.get_text_llm",
        lambda temperature=0.0: _FakeLLM(flat),
    )


def _reset():
    from app.agent.runtime import agent_runtime

    agent_runtime.memory_managers.pop(f"user:{TEST_USER_ID}", None)
    agent_runtime._pending.pop(str(TEST_USER_ID), None)
    return agent_runtime


def _last_txn(title: str) -> Transaction | None:
    db = SessionLocal()
    try:
        return (
            db.query(Transaction)
            .filter(Transaction.user_id == TEST_USER_ID, Transaction.title == title)
            .order_by(Transaction.id.desc())
            .first()
        )
    finally:
        db.close()


async def test_unrelated_message_drops_stale_fields(monkeypatch):
    """Within TTL: an unrelated new record must NOT inherit the abandoned
    flow's category (地铁REL lands with no category, not 饮食REL)."""
    agent_runtime = _reset()
    _cleanup()
    _seed()
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    _patch_classifier(monkeypatch, _ROUND1_NO_AMOUNT.replace("午餐", "午餐REL").replace("饮食", "饮食REL"))
    try:
        r1 = await agent_runtime.chat(text="记个午餐", user_id=TEST_USER_ID)
        assert "金额" in r1["reply"]

        capture: dict = {}
        _patch_classifier(monkeypatch, _ROUND2_UNRELATED, capture)
        r2 = await agent_runtime.chat(text="支出 地铁 8 CNY 八达通REL", user_id=TEST_USER_ID)
        assert "金额" not in r2["reply"]  # new flow completed, not re-asked
        # the judgment is the pending gate's job now (first call), and the
        # router prompt no longer carries resume framing
        assert "是否是对该追问的直接回答" in capture["prompts"][0]
        assert "answers_pending" not in capture["prompts"][-1]

        tx = _last_txn("地铁REL")
        assert tx is not None
        assert tx.original_amount == Decimal("8")
        assert tx.category_id is None  # stale 饮食REL did NOT leak in
        assert str(TEST_USER_ID) not in agent_runtime._pending
    finally:
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        _cleanup()


async def test_related_answer_still_merges(monkeypatch):
    """A real answer (answers_pending omitted → defaults true) still merges
    the saved fields: 午餐REL records with 饮食REL + 32 + 支付宝REL."""
    agent_runtime = _reset()
    _cleanup()
    _seed()
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    _patch_classifier(monkeypatch, _ROUND1_NO_AMOUNT.replace("午餐", "午餐REL").replace("饮食", "饮食REL"))
    try:
        await agent_runtime.chat(text="记个午餐", user_id=TEST_USER_ID)

        _patch_classifier(monkeypatch, _ROUND2_RELATED)
        r2 = await agent_runtime.chat(text="32 支付宝REL", user_id=TEST_USER_ID)
        assert "金额" not in r2["reply"]

        db = SessionLocal()
        try:
            tx = _last_txn("午餐REL")
            assert tx is not None
            assert tx.original_amount == Decimal("32")
            db_cat = db.query(Category).filter(
                Category.user_id == TEST_USER_ID, Category.name == "饮食REL"
            ).first()
            assert tx.category_id == db_cat.id  # merged from the interrupted flow
        finally:
            db.close()
    finally:
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        _cleanup()
