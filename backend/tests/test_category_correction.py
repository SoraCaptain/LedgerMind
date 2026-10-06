"""Category-correction window — one-shot pending after a record whose
category fell back (unmatched-stated warning or history prefill). A bare
category name in the next message rebinds that txn's category; anything
else spends the window and processes as a fresh message — no hijacking.

Runtime e2e on a dedicated high user id (test_agent.py precedent) so the
persisted ChatMessage rows never pollute user-1 history tests. SessionLocal
+ explicit cleanup — runtime's own sessions would roll back a db-fixture
outer transaction mid-test."""

from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models.account import Account
from app.models.category import Category
from app.models.chat_message import ChatMessage
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User

_UID = 99996

pytestmark = pytest.mark.asyncio

_RECORD_UNMATCHED = (
    '{"intent": "record_transaction", "confidence": 0.9, '
    '"data": {"type": "expense", "amount": 50, "currency": "CNY", '
    '"category": "不存在分类ZZQ", "account": "COR账户", "title": "COR题"}, '
    '"detected_currency": null, "currency_mismatch": false}'
)
_RECORD_FRESH = (
    '{"intent": "record_transaction", "confidence": 0.9, '
    '"data": {"type": "expense", "amount": 8, "currency": "CNY", '
    '"account": "COR账户", "title": "COR新题"}, '
    '"detected_currency": null, "currency_mismatch": false}'
)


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


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(Transaction.user_id == _UID).delete(synchronize_session=False)
        db.query(Account).filter(Account.user_id == _UID).delete(synchronize_session=False)
        db.query(Category).filter(Category.user_id == _UID).delete(synchronize_session=False)
        db.query(ChatMessage).filter(ChatMessage.user_id == _UID).delete(synchronize_session=False)
        db.query(Ledger).filter(Ledger.owner_id == _UID).delete(synchronize_session=False)
        db.query(User).filter(User.id == _UID).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _seed():
    db = SessionLocal()
    try:
        db.add_all([
            User(id=_UID, phone="15500000996"),
            Category(user_id=_UID, name="COR甲", type="expense"),
            Account(user_id=_UID, name="COR账户", type="cash", default_currency="CNY",
                    balance=Decimal("0")),
        ])
        db.flush()
        ledger = Ledger(owner_id=_UID, name="COR账本", currency="CNY")
        db.add(ledger)
        db.flush()
        db.get(User, _UID).last_ledger_id = ledger.id
        db.commit()
    finally:
        db.close()


def _reset():
    from app.agent.runtime import agent_runtime

    agent_runtime.memory_managers.pop(f"user:{_UID}", None)
    agent_runtime._pending.pop(str(_UID), None)
    return agent_runtime


def _txn(title: str) -> Transaction | None:
    db = SessionLocal()
    try:
        return (
            db.query(Transaction)
            .filter(Transaction.user_id == _UID, Transaction.title == title)
            .order_by(Transaction.id.desc())
            .first()
        )
    finally:
        db.close()


async def test_correction_window_lifecycle(monkeypatch):
    """① unmatched category opens the window ② a bare category name corrects
    the txn ③ an unrelated message spends the window and records fresh."""
    rt = _reset()
    _cleanup()
    _seed()
    if rt.app is None:
        await rt.initialize()
    _patch_classifier(monkeypatch, _RECORD_UNMATCHED)
    try:
        r1 = await rt.chat(text="记一笔", user_id=_UID)
        assert "回复分类名即可修正" in r1["reply"]
        assert str(_UID) in rt._pending
        tx = _txn("COR题")
        assert tx is not None and tx.category_id is None
        tx_id = tx.id

        # bare category name → deterministic correction, no classifier round
        capture: dict = {}
        _patch_classifier(monkeypatch, _RECORD_UNMATCHED, capture)
        r2 = await rt.chat(text="COR甲", user_id=_UID)
        assert "已把" in r2["reply"] and "COR甲" in r2["reply"]
        assert capture == {}  # corrected without any LLM call
        assert str(_UID) not in rt._pending
        db = SessionLocal()
        try:
            cat = db.query(Category).filter(Category.user_id == _UID, Category.name == "COR甲").first()
        finally:
            db.close()
        corrected = _txn("COR题")
        assert corrected.id == tx_id
        assert corrected.category_id == cat.id

        # reopen, then spend the window on an unrelated record
        await rt.chat(text="再记一笔", user_id=_UID)
        assert str(_UID) in rt._pending
        _patch_classifier(monkeypatch, _RECORD_FRESH)
        r4 = await rt.chat(text="地铁COR 8", user_id=_UID)
        assert "已记录" in r4["reply"]
        assert str(_UID) not in rt._pending
        assert _txn("COR新题") is not None
        second = _txn("COR题")
        assert second.id != tx_id and second.category_id is None
    finally:
        rt._pending.pop(str(_UID), None)
        _cleanup()


async def test_command_shaped_text_not_consumed(monkeypatch):
    """把#N改成X is a command, not a bare category name — it must reach the
    classifier even with an open window (typo tier would otherwise eat it
    as a correction for the pending txn)."""
    rt = _reset()
    _cleanup()
    _seed()
    if rt.app is None:
        await rt.initialize()
    _patch_classifier(monkeypatch, _RECORD_UNMATCHED)
    try:
        await rt.chat(text="记一笔", user_id=_UID)
        assert str(_UID) in rt._pending

        _patch_classifier(monkeypatch, _RECORD_FRESH)
        r = await rt.chat(text="把#12改成餐饮", user_id=_UID)
        assert "已把" not in r["reply"]
        assert "已记录" in r["reply"]  # fresh processing, not a correction
        assert _txn("COR题").category_id is None
    finally:
        rt._pending.pop(str(_UID), None)
        _cleanup()


async def test_correction_window_ttl(monkeypatch):
    """An expired window never captures the next message."""
    rt = _reset()
    _cleanup()
    _seed()
    if rt.app is None:
        await rt.initialize()
    _patch_classifier(monkeypatch, _RECORD_UNMATCHED)
    try:
        await rt.chat(text="记一笔", user_id=_UID)
        assert str(_UID) in rt._pending
        # far monotonic past — unconditional even on a host up < TTL
        rt._pending[str(_UID)]["ts"] = -1e9

        _patch_classifier(monkeypatch, _RECORD_FRESH)
        r2 = await rt.chat(text="COR甲", user_id=_UID)
        assert "已把" not in r2["reply"]  # fresh processing, not a correction
        assert _txn("COR题").category_id is None
    finally:
        rt._pending.pop(str(_UID), None)
        _cleanup()
