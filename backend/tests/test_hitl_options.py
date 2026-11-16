"""HITL clarify quick options — buttons additive to free typing.

Regression: interrupt sites attach top-N habit-ranked options via
`interrupt_payload`, the runtime surfaces them in the chat response, and the
button VALUES go through the unchanged typing path (free text still works,
accounts outside the top-N stay type-ins).

Runtime e2e tests seed via SessionLocal + explicit cleanup (NOT the
transactional `db` fixture): runtime.chat() opens its own SessionLocal
sessions on the same StaticPool connection, whose commit/rollback would
otherwise roll back the fixture's outer transaction mid-test.
"""

from datetime import datetime, timedelta
from decimal import Decimal

import json

import pytest

from app.database import SessionLocal
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.models.user import User

from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

_RECORD_NO_ACCOUNT = (
    '{"intent": "record_transaction", "confidence": 0.9, '
    '"data": {"type": "expense", "amount": 50, "category": "饮食", "title": "午餐", "currency": "CNY"}, '
    '"detected_currency": null, "currency_mismatch": false}'
)
_RECORD_NO_AMOUNT = (
    '{"intent": "record_transaction", "confidence": 0.9, '
    '"data": {"type": "expense", "category": "饮食", "title": "午餐"}, '
    '"detected_currency": null, "currency_mismatch": false}'
)

_TITLES = ("午餐", "晚餐")
_ACCOUNT_NAMES = ("支付宝", "八达通", "现金")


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
        db.query(Category).filter(
            Category.user_id == TEST_USER_ID, Category.name == "饮食"
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _seed_accounts_with_usage() -> int:
    """支付宝(3×饮食) > 八达通(1×饮食); 现金 exists but never used.
    Returns the seeded 支付宝 account id (plain int — the ORM instance
    detaches once the seeding session closes)."""
    db = SessionLocal()
    try:
        ledger_id = db.get(User, TEST_USER_ID).last_ledger_id
        cat = Category(user_id=TEST_USER_ID, name="饮食", type="expense")
        alipay = Account(user_id=TEST_USER_ID, name="支付宝", type="alipay",
                         default_currency="CNY", balance=Decimal("0"))
        octopus = Account(user_id=TEST_USER_ID, name="八达通", type="debit_card",
                          default_currency="CNY", balance=Decimal("0"))
        cash = Account(user_id=TEST_USER_ID, name="现金", type="cash",
                       default_currency="CNY", balance=Decimal("0"))
        db.add_all([cat, alipay, octopus, cash])
        db.flush()
        base = datetime.utcnow()
        for i in range(3):
            db.add(Transaction(type="expense", user_id=TEST_USER_ID, ledger_id=ledger_id,
                               category_id=cat.id, account_id=alipay.id,
                               original_amount=Decimal("32"), currency="CNY",
                               base_amount=Decimal("32"), base_currency="CNY",
                               title="午餐", txn_date=base - timedelta(days=i)))
        db.add(Transaction(type="expense", user_id=TEST_USER_ID, ledger_id=ledger_id,
                           category_id=cat.id, account_id=octopus.id,
                           original_amount=Decimal("20"), currency="CNY",
                           base_amount=Decimal("20"), base_currency="CNY",
                           title="晚餐", txn_date=base - timedelta(days=1)))
        db.commit()
        return alipay.id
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
    # record resume-merge is the extractor's job now — feed it the canned data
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
    return agent_runtime, suggestions_mod


async def test_missing_account_returns_ranked_options(monkeypatch):
    """Options = accounts ranked by category-scoped usage, capped at 3;
    unused accounts (现金) don't qualify — they stay type-ins."""
    agent_runtime, suggestions_mod = _reset_runtime()
    _cleanup()
    _seed_accounts_with_usage()
    _patch_classifier(monkeypatch, _RECORD_NO_ACCOUNT)
    if agent_runtime.app is None:
        await agent_runtime.initialize()
    try:
        r = await agent_runtime.chat(text="记个午餐 50", user_id=TEST_USER_ID)
        assert r["reply"].startswith("用哪个账户付款")
        assert r["options"] == [
            {"label": "支付宝", "value": "支付宝"},
            {"label": "八达通", "value": "八达通"},
        ]
    finally:
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        _cleanup()


async def test_button_value_completes_record(monkeypatch):
    """Clicking a button just sends its value as text — the unchanged typing
    path completes the pending record."""
    agent_runtime, _ = _reset_runtime()
    _cleanup()
    alipay = _seed_accounts_with_usage()
    _patch_classifier(monkeypatch, _RECORD_NO_ACCOUNT)
    if agent_runtime.app is None:
        await agent_runtime.initialize()
    try:
        await agent_runtime.chat(text="记个午餐 50", user_id=TEST_USER_ID)

        # "click" = send the button value; classifier fills account from it
        _patch_classifier(monkeypatch, (
            '{"intent": "record_transaction", "confidence": 0.9, '
            '"data": {"type": "expense", "amount": 50, "category": "饮食", '
            '"title": "午餐", "account": "支付宝", "currency": "CNY"}, '
            '"detected_currency": null, "currency_mismatch": false}'
        ))
        r2 = await agent_runtime.chat(text="支付宝", user_id=TEST_USER_ID)
        assert "用哪个账户" not in r2["reply"]

        db = SessionLocal()
        try:
            tx = db.query(Transaction).filter(
                Transaction.user_id == TEST_USER_ID,
                Transaction.title == "午餐",
                Transaction.original_amount == Decimal("50"),
            ).first()
            assert tx is not None and tx.account_id == alipay
        finally:
            db.close()
    finally:
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        _cleanup()


async def test_missing_amount_has_no_options(monkeypatch):
    agent_runtime, _ = _reset_runtime()
    _cleanup()
    _patch_classifier(monkeypatch, _RECORD_NO_AMOUNT)
    if agent_runtime.app is None:
        await agent_runtime.initialize()
    try:
        r = await agent_runtime.chat(text="记个午餐", user_id=TEST_USER_ID)
        assert "金额" in r["reply"]
        assert r["options"] is None
    finally:
        agent_runtime._pending.pop(str(TEST_USER_ID), None)
        _cleanup()


async def test_mismatch_menu_options():
    """Currency-mismatch first ask carries the ①②③ options."""
    from app.agent.graphs.nodes.transactions import record_transaction_node

    result = await record_transaction_node({
        "text": "午餐 500 JPY",
        "user_id": TEST_USER_ID,
        "current_ledger_id": 1,
        "current_ledger_currency": "HKD",
        "current_ledger_name": "TestLedger",
        "preliminary_data": {
            "type": "expense", "amount": 500, "currency": "JPY",
            "category": "饮食", "title": "午餐", "account": "支付宝",
        },
        "asked_count": 0,
    })
    options = result["interrupt_payload"]["options"]
    assert [o["value"] for o in options] == ["1", "2", "3", "4"]
    assert options[0]["label"].startswith("① 保留 JPY")
    assert options[3]["label"].startswith("④")


async def test_switch_ledger_options_exclude_current(client, db):
    """Ledger quick options list every ledger EXCEPT the active one."""
    from app.models.ledger import Ledger
    from app.agent.graphs.nodes.txn_flows import _ledger_options

    other = Ledger(owner_id=TEST_USER_ID, name="旅行", currency="JPY")
    db.add(other)
    db.flush()
    ledgers = [
        {"id": 1, "name": "TestLedger", "currency": "CNY"},
        {"id": other.id, "name": "旅行", "currency": "JPY"},
    ]
    options = _ledger_options({"current_ledger_id": 1}, ledgers)
    assert options == [{"label": "旅行（JPY）", "value": "旅行"}]
