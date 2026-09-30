"""Currency-mismatch option ③: switch ledger AND record there.

Regression: the mismatch guard trusted the classifier's currency_mismatch
flag, which re-evaluates to False on every HITL resume — replying 「3」
skipped the whole mismatch block and recorded straight into the CURRENT
ledger. The guard now compares currencies objectively, and option ③ lists
the user's ledgers, switches the active one, and records the pending txn
into it.
"""

import pytest

pytestmark = pytest.mark.asyncio

from app.agent.graphs.nodes.transactions import record_transaction_node
from app.database import SessionLocal
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User

_UID = 791


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(Transaction.user_id == _UID).delete(synchronize_session=False)
        db.query(Account).filter(Account.user_id == _UID).delete(synchronize_session=False)
        db.query(Ledger).filter(Ledger.owner_id == _UID).delete(synchronize_session=False)
        db.query(User).filter(User.id == _UID).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


@pytest.fixture(autouse=True)
def ledgers():
    _cleanup()
    db = SessionLocal()
    try:
        db.add(User(id=_UID, phone="+79100000000", base_currency="JPY"))
        db.flush()
        jpy = Ledger(owner_id=_UID, name="日币", currency="JPY")
        hkd = Ledger(owner_id=_UID, name="港币日常", currency="HKD")
        db.add_all([jpy, hkd])
        db.flush()
        u = db.get(User, _UID)
        u.last_ledger_id = jpy.id
        acc = Account(user_id=_UID, name="恒生银行", type="bank", default_currency="HKD")
        db.add(acc)
        db.commit()
        yield jpy.id, hkd.id
    finally:
        db.close()
        _cleanup()


def _state(text: str, prelim: dict, ledger_id: int, asked: int, **extra) -> dict:
    return {
        "text": text, "user_id": _UID,
        "current_ledger_id": ledger_id, "current_ledger_currency": "JPY",
        "current_ledger_name": "日币", "has_any_ledger": True,
        "conversation_history": [], "retry_count": 0, "max_retries": 2,
        "asked_count": asked,
        "preliminary_data": prelim, **extra,
    }


async def test_reply_3_records_into_switched_ledger(ledgers):
    jpy_id, hkd_id = ledgers
    pending = {
        "type": "income", "amount": 390, "currency": "HKD",
        "account": "恒生银行", "title": "报销",
    }

    # resume answering ③ → asks WHICH ledger (lists them)
    r1 = await record_transaction_node(_state("3", {**pending, "user_choice": None}, jpy_id, asked=1,
                                            hitl_data=pending))
    q = r1.get("pending_interrupt_reason") or ""
    assert "切到哪本账本" in q and "港币日常（HKD）" in q
    assert r1["preliminary_data"]["user_choice"] == "switch_ledger"

    # answer the ledger name → switches + records INTO it
    r2 = await record_transaction_node(_state("港币日常", r1["preliminary_data"], jpy_id, asked=2,
                                              hitl_data=pending))
    assert "已记录 income" in r2["reply"], r2
    assert "已切换到账本「港币日常」" in r2["reply"]
    # no ≈ conversion note (HKD txn in an HKD ledger)
    assert "≈" not in r2["reply"]

    db = SessionLocal()
    try:
        tx = db.query(Transaction).filter(Transaction.user_id == _UID).one()
        assert tx.ledger_id == hkd_id
        assert tx.currency == "HKD" and tx.base_currency == "HKD"
        assert db.get(User, _UID).last_ledger_id == hkd_id  # active ledger switched
    finally:
        db.close()


async def test_mismatch_menu_still_asks_on_first_round(ledgers):
    jpy_id, _ = ledgers
    r = await record_transaction_node(_state("收入 恒生银行 390 报销",
                                             {"type": "income", "amount": 390, "currency": "HKD",
                                              "account": "恒生银行", "title": "报销"},
                                             jpy_id, asked=0))
    q = r.get("pending_interrupt_reason") or ""
    assert "当前账本是 JPY" in q and "③" in q


async def test_menu_answer_returns_to_asking_intent():
    """「3」 answering a pending menu must route back to the asking intent —
    the classifier used to re-read it as switch_ledger and hijack the flow."""
    from unittest.mock import AsyncMock, patch

    from app.agent.graphs.classifier import intent_classifier_node

    with patch("app.agent.graphs.classifier.get_text_llm") as llm_factory:
        result = await intent_classifier_node({
            "text": "3",
            "user_id": 1,
            "conversation_history": [],
            "intent": "record_transaction",
            "pending_question": "当前账本是 JPY，你输入了 HKD。是要：①…③…",
            "preliminary_data": {"type": "income", "amount": 390},
        })
    assert result["intent"] == "record_transaction"
    assert result["preliminary_data"]["amount"] == 390
    llm_factory.assert_not_called()  # deterministic, no LLM burn


async def test_ledger_name_answer_returns_to_record_flow():
    """Regression: answering the ledger-choice round with a LEDGER NAME
    (「港币日常」) was classified as a standalone switch_ledger intent — the
    ledger switched but the pending transaction was dropped."""
    from unittest.mock import patch

    from app.agent.graphs.classifier import intent_classifier_node

    with patch("app.agent.graphs.classifier.get_text_llm") as llm_factory:
        result = await intent_classifier_node({
            "text": "港币日常",
            "user_id": 1,
            "conversation_history": [],
            "intent": "record_transaction",
            "pending_question": "切到哪本账本？切好后这笔会自动记入该账本：…",
            "preliminary_data": {
                "type": "income", "amount": 60, "currency": "HKD",
                "account": "恒生", "user_choice": "switch_ledger",
            },
        })
    assert result["intent"] == "record_transaction"
    assert result["preliminary_data"]["amount"] == 60
    llm_factory.assert_not_called()
