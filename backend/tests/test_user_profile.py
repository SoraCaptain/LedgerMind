"""L2 user_profiles — LLM-summarized portrait, persisted + prompt-injected.

Covers: refresh writes/overwrites the row (mocked LLM), GET/POST endpoints,
classifier prompt injection via runtime threading, staleness TTL, and the
fire-and-forget refresh never breaking chat.

Runtime e2e — SessionLocal + explicit cleanup where agent_runtime is involved.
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
from app.models.user_profile import UserProfile

from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

PROFILE_URL = "/api/v1/agent/profile"


class _FakeProfileLLM:
    summary = "高频交通与饮食，常用八达通和支付宝，单笔 8-32 HKD。"

    async def ainvoke(self, messages):
        class _Resp:
            content = self.summary

        return _Resp()


def _patch_profile_llm(monkeypatch, summary: str | None = None):
    if summary is not None:
        _FakeProfileLLM.summary = summary
    monkeypatch.setattr(
        "app.services.user_profile.get_text_llm",
        lambda temperature=0.0: _FakeProfileLLM(),
    )


def _cleanup():
    db = SessionLocal()
    try:
        db.query(UserProfile).filter(UserProfile.user_id == TEST_USER_ID).delete(
            synchronize_session=False
        )
        db.query(Transaction).filter(
            Transaction.user_id == TEST_USER_ID, Transaction.title == "画像午餐"
        ).delete(synchronize_session=False)
        db.query(Account).filter(
            Account.user_id == TEST_USER_ID, Account.name == "画像支付宝"
        ).delete(synchronize_session=False)
        db.query(Category).filter(
            Category.user_id == TEST_USER_ID, Category.name == "画像饮食"
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _cleanup_mixed():
    """Rows seeded by test_profile_stats_splits_categories_by_currency."""
    db = SessionLocal()
    try:
        db.query(Transaction).filter(
            Transaction.user_id == TEST_USER_ID,
            Transaction.title.in_(("画像混币CNY", "画像混币HKD")),
        ).delete(synchronize_session=False)
        db.query(Account).filter(
            Account.user_id == TEST_USER_ID, Account.name == "画像混币现金"
        ).delete(synchronize_session=False)
        db.query(Category).filter(
            Category.user_id == TEST_USER_ID, Category.name == "画像混币饮食"
        ).delete(synchronize_session=False)
        db.query(Ledger).filter(
            Ledger.owner_id == TEST_USER_ID, Ledger.name == "画像HK账本"
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _seed_history():
    db = SessionLocal()
    try:
        from app.models.user import User

        ledger_id = db.get(User, TEST_USER_ID).last_ledger_id
        cat = Category(user_id=TEST_USER_ID, name="画像饮食", type="expense")
        acct = Account(user_id=TEST_USER_ID, name="画像支付宝", type="alipay",
                       default_currency="CNY", balance=Decimal("0"))
        db.add_all([cat, acct])
        db.flush()
        base = datetime.utcnow()
        for i in range(3):
            db.add(Transaction(
                type="expense", user_id=TEST_USER_ID, ledger_id=ledger_id,
                category_id=cat.id, account_id=acct.id,
                original_amount=Decimal("32"), currency="CNY",
                base_amount=Decimal("32"), base_currency="CNY",
                title="画像午餐", txn_date=base - timedelta(days=i),
            ))
        db.commit()
    finally:
        db.close()


def _reset_runtime():
    from app.agent.runtime import agent_runtime
    from app.services import suggestions as suggestions_mod

    agent_runtime.memory_managers.pop(f"user:{TEST_USER_ID}", None)
    agent_runtime._pending.pop(str(TEST_USER_ID), None)
    suggestions_mod._groups_cache.clear()
    return agent_runtime


async def test_refresh_endpoint_writes_and_overwrites(client, db, monkeypatch):
    _patch_profile_llm(monkeypatch)
    r1 = client.post(f"{PROFILE_URL}/refresh")
    assert r1.status_code == 200
    body = r1.json()
    assert body["summary"] == _FakeProfileLLM.summary
    assert body["updated_at"]

    _patch_profile_llm(monkeypatch, "更新后的画像。")
    r2 = client.post(f"{PROFILE_URL}/refresh")
    assert r2.json()["summary"] == "更新后的画像。"
    # exactly one row, overwritten in place
    assert db.query(UserProfile).filter(UserProfile.user_id == TEST_USER_ID).count() == 1

    got = client.get(PROFILE_URL)
    assert got.status_code == 200
    assert got.json()["summary"] == "更新后的画像。"


async def test_get_before_first_refresh_is_empty(client, db):
    got = client.get(PROFILE_URL)
    assert got.status_code == 200
    assert got.json() == {"summary": "", "updated_at": None}


async def test_profile_reaches_classifier_prompt(monkeypatch):
    """chat() threads the persisted summary into the system prompt."""
    agent_runtime = _reset_runtime()
    _cleanup()
    try:
        db = SessionLocal()
        try:
            db.add(UserProfile(user_id=TEST_USER_ID, summary="高频交通与饮食。",
                               updated_at=datetime.utcnow()))
            db.commit()
        finally:
            db.close()

        captured: dict = {}

        class _FakeClassifier:
            async def ainvoke(self, messages):
                captured["system"] = messages[0]["content"]

                class _Resp:
                    content = ('{"intent": "help", "confidence": 0.9, "data": {}, '
                               '"detected_currency": null, "currency_mismatch": false}')

                return _Resp()

        monkeypatch.setattr(
            "app.agent.graphs.classifier.get_text_llm",
            lambda temperature=0.0: _FakeClassifier(),
        )
        if agent_runtime.app is None:
            await agent_runtime.initialize()

        await agent_runtime.chat(text="你好", user_id=TEST_USER_ID)
        assert "用户画像：高频交通与饮食。" in captured["system"]
    finally:
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        _cleanup()


async def test_stale_profile_triggers_background_refresh(monkeypatch):
    """A >24h-old profile triggers a fire-and-forget refresh that persists
    the new summary."""
    agent_runtime = _reset_runtime()
    _cleanup()
    _seed_history()
    _patch_profile_llm(monkeypatch)
    if agent_runtime.app is None:
        await agent_runtime.initialize()

    class _NoopLLM:
        async def ainvoke(self, messages):
            class _Resp:
                content = ('{"intent": "help", "confidence": 0.9, "data": {}, '
                           '"detected_currency": null, "currency_mismatch": false}')

            return _Resp()

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _NoopLLM(),
    )
    try:
        db = SessionLocal()
        try:
            db.add(UserProfile(user_id=TEST_USER_ID, summary="旧画像。",
                               updated_at=datetime.utcnow() - timedelta(hours=25)))
            db.commit()
        finally:
            db.close()

        await agent_runtime.chat(text="你好", user_id=TEST_USER_ID)
        # background task was spawned — let the event loop run it to completion
        await __import__("asyncio").sleep(0.05)

        db = SessionLocal()
        try:
            row = db.get(UserProfile, TEST_USER_ID)
            assert row is not None
            assert row.summary == _FakeProfileLLM.summary  # refreshed
            assert row.updated_at > datetime.utcnow() - timedelta(minutes=1)
        finally:
            db.close()
    finally:
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        _cleanup()


async def test_profile_stats_splits_categories_by_currency():
    """top_categories_90d groups by (category, base_currency) — base_amount
    is booked per-ledger currency, a cross-ledger sum is meaningless."""
    from app.services import suggestions as suggestions_mod
    from app.services.user_profile import _profile_stats

    _cleanup_mixed()
    suggestions_mod._groups_cache.clear()
    try:
        db = SessionLocal()
        try:
            user = db.get(User, TEST_USER_ID)
            hkd = Ledger(owner_id=user.id, name="画像HK账本", currency="HKD")
            db.add(hkd)
            db.flush()
            cat = Category(user_id=TEST_USER_ID, name="画像混币饮食", type="expense")
            acct = Account(user_id=TEST_USER_ID, name="画像混币现金", type="cash",
                           default_currency="HKD", balance=Decimal("0"))
            db.add_all([cat, acct])
            db.flush()
            yesterday = datetime.utcnow() - timedelta(days=1)
            db.add(Transaction(type="expense", user_id=TEST_USER_ID,
                               ledger_id=user.last_ledger_id, category_id=cat.id,
                               account_id=acct.id, original_amount=Decimal("100"),
                               currency="CNY", base_amount=Decimal("100"),
                               base_currency="CNY", title="画像混币CNY",
                               txn_date=yesterday))
            db.add(Transaction(type="expense", user_id=TEST_USER_ID,
                               ledger_id=hkd.id, category_id=cat.id,
                               account_id=acct.id, original_amount=Decimal("700"),
                               currency="HKD", base_amount=Decimal("700"),
                               base_currency="HKD", title="画像混币HKD",
                               txn_date=yesterday))
            db.commit()

            stats = _profile_stats(db, user)
        finally:
            db.close()

        rows = [r for r in stats["top_categories_90d"] if r["category"] == "画像混币饮食"]
        assert {(r["currency"], r["total"], r["count"]) for r in rows} == {
            ("CNY", 100.0, 1), ("HKD", 700.0, 1),
        }
    finally:
        suggestions_mod._groups_cache.clear()
        _cleanup_mixed()
