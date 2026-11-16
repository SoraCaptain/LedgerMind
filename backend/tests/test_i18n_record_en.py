"""Slice-1 EN pilot (I18N_DESIGN.md): the record flow speaks English when
reply_lang="en" (the router derives it from Accept-Language), and Chinese
byte-for-byte as before otherwise.

Runtime e2e tests seed via SessionLocal + explicit cleanup (NOT the
transactional `db` fixture): runtime.chat() opens its own SessionLocal
sessions on the same StaticPool connection — see tests/test_hitl_options.py.
"""

import json
from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models.account import Account
from app.models.transaction import Transaction

from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

_RECORD_NO_ACCOUNT = (
    '{"intent": "record_transaction", "confidence": 0.9, '
    '"data": {"type": "expense", "amount": 45, "title": "lunch", "currency": "CNY"}, '
    '"detected_currency": null, "currency_mismatch": false}'
)
_RECORD_WITH_ACCOUNT = (
    '{"intent": "record_transaction", "confidence": 0.9, '
    '"data": {"type": "expense", "amount": 45, "title": "lunch", '
    '"account": "Alipay", "currency": "CNY"}, '
    '"detected_currency": null, "currency_mismatch": false}'
)

_TITLES = ("lunch",)
_ACCOUNT_NAMES = ("Alipay", "AlipayTest")


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(
            Transaction.user_id == TEST_USER_ID,
            Transaction.title.in_(_TITLES),
        ).delete(synchronize_session=False)
        db.query(Account).filter(
            Account.user_id == TEST_USER_ID, Account.name.in_(_ACCOUNT_NAMES)
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _seed_alipay() -> int:
    db = SessionLocal()
    try:
        acc = Account(user_id=TEST_USER_ID, name="Alipay", type="alipay",
                      default_currency="CNY", balance=Decimal("0"))
        db.add(acc)
        db.commit()
        return acc.id
    finally:
        db.close()


def _patch_classifier(monkeypatch, payload: str):
    class _FakeLLM:
        def __init__(self, content: str):
            self.content = content

        async def ainvoke(self, messages):
            class _Resp:
                content = self.content

            return _Resp()

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM(payload),
    )
    flat = json.dumps(json.loads(payload).get("data") or {}, ensure_ascii=False)
    monkeypatch.setattr(
        "app.agent.graphs.extractors.get_text_llm",
        lambda temperature=0.0: _FakeLLM(flat),
    )


def _reset_runtime():
    from app.agent.runtime import agent_runtime
    from app.services import suggestions as suggestions_mod

    agent_runtime.memory_managers.pop(f"user:{TEST_USER_ID}", None)
    agent_runtime._pending.pop(str(TEST_USER_ID), None)
    suggestions_mod._groups_cache.clear()
    return agent_runtime


async def test_en_record_pilot_full_flow(monkeypatch):
    """EN session: "lunch 45" → English account ask → "Alipay" → English
    success reply → txn recorded (slice-1 done-when)."""
    agent_runtime = _reset_runtime()
    _cleanup()
    alipay_id = _seed_alipay()
    _patch_classifier(monkeypatch, _RECORD_NO_ACCOUNT)
    if agent_runtime.app is None:
        await agent_runtime.initialize()
    try:
        r1 = await agent_runtime.chat(text="lunch 45", user_id=TEST_USER_ID, reply_lang="en")
        assert r1["reply"] == "Which account did you pay from? (or type another account)"

        # resume: the pending checkpoint carries reply_lang forward
        _patch_classifier(monkeypatch, _RECORD_WITH_ACCOUNT)
        r2 = await agent_runtime.chat(text="Alipay", user_id=TEST_USER_ID, reply_lang="en")
        assert r2["reply"].startswith("✅ Recorded expense · Uncategorized · 45 CNY"), r2["reply"]
        assert "\n💳 Alipay" in r2["reply"]
        assert "#ID" in r2["reply"]
        assert "已记录" not in r2["reply"] and "未分类" not in r2["reply"]

        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(
                Transaction.user_id == TEST_USER_ID, Transaction.title == "lunch"
            ).one()
            assert tx.account_id == alipay_id
            assert tx.original_amount == Decimal("45") and tx.currency == "CNY"
        finally:
            db.close()
    finally:
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        _cleanup()


async def test_zh_record_flow_byte_identical(monkeypatch):
    """No reply_lang (or "zh") → the exact Chinese strings as before the
    catalog existed — zero behavior change for zh users (pin 1)."""
    agent_runtime = _reset_runtime()
    _cleanup()
    _seed_alipay()
    _patch_classifier(monkeypatch, _RECORD_NO_ACCOUNT)
    if agent_runtime.app is None:
        await agent_runtime.initialize()
    try:
        r1 = await agent_runtime.chat(text="lunch 45", user_id=TEST_USER_ID)
        assert r1["reply"] == "用哪个账户付款？（或直接输入其他账户）"

        _patch_classifier(monkeypatch, _RECORD_WITH_ACCOUNT)
        r2 = await agent_runtime.chat(text="Alipay", user_id=TEST_USER_ID, reply_lang="zh")
        assert r2["reply"].startswith("✅ 已记录 expense · 未分类 · 45 CNY\n💳 Alipay\n#ID"), r2["reply"]
    finally:
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        _cleanup()


async def test_en_missing_amount_ask(monkeypatch):
    agent_runtime = _reset_runtime()
    _cleanup()
    _patch_classifier(monkeypatch, (
        '{"intent": "record_transaction", "confidence": 0.9, '
        '"data": {"type": "expense", "title": "lunch", "currency": "CNY"}, '
        '"detected_currency": null, "currency_mismatch": false}'
    ))
    if agent_runtime.app is None:
        await agent_runtime.initialize()
    try:
        r = await agent_runtime.chat(text="lunch", user_id=TEST_USER_ID, reply_lang="en")
        assert r["reply"] == "How much was this?"
        assert r["options"] is None
    finally:
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        _cleanup()


async def test_en_currency_mismatch_rounds():
    """Mismatch HITL rounds render English end-to-end: menu → manual rate
    → recorded (with the ≈ conversion note)."""
    from app.agent.graphs.nodes.transactions import record_transaction_node

    _cleanup()
    alipay_id = _seed_alipay()
    pending = {
        "type": "expense", "amount": 500, "currency": "JPY",
        "account": "Alipay", "title": "lunch",
    }
    base_state = {
        "user_id": TEST_USER_ID,
        "current_ledger_id": 1, "current_ledger_currency": "CNY",
        "current_ledger_name": "TestLedger", "has_any_ledger": True,
        "conversation_history": [], "asked_count": 0,
        "reply_lang": "en",
        "preliminary_data": pending, "hitl_data": pending,
    }
    try:
        r1 = await record_transaction_node(base_state)
        q1 = r1["pending_interrupt_reason"]
        assert q1.startswith("The active ledger is CNY, you entered JPY.")
        assert "① Keep JPY (enter a rate)" in q1
        assert [o["value"] for o in r1["interrupt_payload"]["options"]] == ["1", "2", "3", "4"]
        assert r1["interrupt_payload"]["options"][0]["label"] == "① Keep JPY (enter a rate)"

        # answer ① → asks for the rate, in English
        r2 = await record_transaction_node({
            **base_state, "text": "1", "asked_count": 1,
            "preliminary_data": r1["preliminary_data"],
        })
        assert r2["pending_interrupt_reason"] == "Enter the rate for JPY→CNY:"
        assert r2["preliminary_data"]["user_choice"] == "user_rate"

        # give the rate → records with the ≈ base note
        r3 = await record_transaction_node({
            **base_state, "text": "0.05", "asked_count": 2,
            "preliminary_data": r2["preliminary_data"],
        })
        assert r3["reply"].startswith("✅ Recorded expense · Uncategorized · 500 JPY"), r3["reply"]
        assert "≈" in r3["reply"] and "#ID" in r3["reply"]

        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(
                Transaction.user_id == TEST_USER_ID,
                Transaction.title == "lunch", Transaction.currency == "JPY",
            ).one()
            assert tx.account_id == alipay_id
            assert str(tx.exchange_rate) in ("0.05", "0.050000")
        finally:
            db.close()
    finally:
        _cleanup()


async def test_en_account_clarify_text():
    """Unresolvable account answer → English clarify with the account list."""
    from app.agent.graphs.resolvers import _account_clarify_text

    _cleanup()
    _seed_alipay()
    db = SessionLocal()
    try:
        en = _account_clarify_text(db, "Revolut", TEST_USER_ID, "not_found", lang="en")
        assert 'account "Revolut" not found.' in en
        assert "Available accounts: Alipay" in en
        zh = _account_clarify_text(db, "Revolut", TEST_USER_ID, "not_found")
        assert zh.startswith("未找到账户「Revolut」。")
    finally:
        db.close()
        _cleanup()


async def test_router_passes_reply_lang_from_accept_language(client, monkeypatch):
    """The REST entry normalizes Accept-Language (en* → en, else zh) and
    forwards it as runtime.chat(reply_lang=...) — the pin-1 contract the
    frontend already implements (api.ts sends it on every request)."""
    from app.routers.agent import _reply_lang

    # normalization unit contract
    assert _reply_lang("en") == "en"
    assert _reply_lang("en-US,en;q=0.9") == "en"
    assert _reply_lang("zh") == "zh"
    assert _reply_lang("zh-TW,zh;q=0.8") == "zh"
    assert _reply_lang(None) == "zh"
    assert _reply_lang("fr-CH,fr;q=0.9") == "zh"

    calls = []

    class _StubRuntime:
        async def chat(self, **kw):
            calls.append(kw)
            return {"reply": "ok"}

    monkeypatch.setattr("app.routers.agent.agent_runtime", _StubRuntime())
    client.post("/api/v1/agent/chat", json={"text": "hi"})
    assert calls[-1]["reply_lang"] == "zh"
    client.post("/api/v1/agent/chat", json={"text": "hi"},
                headers={"Accept-Language": "en-GB,en;q=0.8"})
    assert calls[-1]["reply_lang"] == "en"
    client.post("/api/v1/agent/chat", json={"text": "hi"},
                headers={"Accept-Language": "zh-HK,zh;q=0.9,en;q=0.5"})
    assert calls[-1]["reply_lang"] == "zh"
