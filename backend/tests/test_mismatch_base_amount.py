"""Currency-mismatch option ④: type the base (ledger-currency) amount.

The user knows the converted value (receipt shows both denominations, mental
conversion) — the record keeps the original currency and books the typed
value as base_amount verbatim, deriving the rate from it. The bare-number
answer round also must not let the record extractor's resume merge overwrite
the parked amount/currency (「92人民币」 answers would corrupt amount=92 +
currency=CNY) — the flow stashes them like the transfer-side rounds do.
"""

import pytest

pytestmark = pytest.mark.asyncio

from app.agent.graphs.nodes.transactions import record_transaction_node
from app.database import SessionLocal
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User

_UID = 793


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
def cny_ledger():
    _cleanup()
    db = SessionLocal()
    try:
        db.add(User(id=_UID, phone="+79100000002", base_currency="CNY"))
        db.flush()
        ledger = Ledger(owner_id=_UID, name="日常", currency="CNY")
        db.add(ledger)
        db.flush()
        u = db.get(User, _UID)
        u.last_ledger_id = ledger.id
        db.add(Account(user_id=_UID, name="恒生", type="bank", default_currency="HKD"))
        db.commit()
        yield ledger.id
    finally:
        db.close()
        _cleanup()


def _state(text: str, prelim: dict, ledger_id: int, asked: int, **extra) -> dict:
    return {
        "text": text, "user_id": _UID,
        "current_ledger_id": ledger_id, "current_ledger_currency": "CNY",
        "current_ledger_name": "日常", "has_any_ledger": True,
        "conversation_history": [], "retry_count": 0, "max_retries": 2,
        "asked_count": asked,
        "preliminary_data": prelim, **extra,
    }


_PENDING = {
    "type": "expense", "amount": 100, "currency": "HKD",
    "account": "恒生", "title": "午餐",
}


async def test_menu_carries_fourth_option(cny_ledger):
    r = await record_transaction_node(_state("午餐 100 HKD 恒生", _PENDING, cny_ledger, asked=0))
    q = r.get("pending_interrupt_reason") or ""
    assert "当前账本是 CNY" in q and "④" in q and "①/②/③/④" in q
    assert [o["value"] for o in r["interrupt_payload"]["options"]] == ["1", "2", "3", "4"]


async def test_answer_4_asks_base_and_stashes_original(cny_ledger):
    r = await record_transaction_node(
        _state("4", {**_PENDING, "user_choice": None}, cny_ledger, asked=1, hitl_data=_PENDING)
    )
    q = r.get("pending_interrupt_reason") or ""
    assert "折合多少 CNY" in q and "100 HKD" in q
    parked = r["preliminary_data"]
    assert parked["user_choice"] == "user_base"
    assert parked["amount"] is None and parked["orig_amount"] == "100"
    assert parked["orig_currency"] == "HKD"


async def test_base_answer_records_exact_base_with_derived_rate(cny_ledger):
    ask = await record_transaction_node(
        _state("4", {**_PENDING, "user_choice": None}, cny_ledger, asked=1, hitl_data=_PENDING)
    )
    # the extractor's resume merge re-emits the answer as amount/currency —
    # exactly the overwrite the stash must survive
    r = await record_transaction_node(_state(
        "92人民币",
        {**_PENDING, "amount": 92, "currency": "CNY"},
        cny_ledger, asked=2,
        hitl_data=ask["preliminary_data"],
    ))
    assert "已记录 expense" in r["reply"], r
    assert "≈ 92 CNY" in r["reply"]

    db = SessionLocal()
    try:
        tx = db.query(Transaction).filter(Transaction.user_id == _UID).one()
        assert float(tx.original_amount) == 100 and tx.currency == "HKD"
        assert float(tx.base_amount) == 92 and tx.base_currency == "CNY"
        assert float(tx.exchange_rate) == pytest.approx(0.92)
        assert tx.foreign_currency == "HKD"
        assert float(tx.foreign_currency_rate) == pytest.approx(0.92)
    finally:
        db.close()


async def test_base_answer_bare_number_and_thousands_separator(cny_ledger):
    from app.agent.graphs.nodes.txn_flows import _parse_base_amount
    from decimal import Decimal

    assert _parse_base_amount("92") == Decimal("92")
    assert _parse_base_amount("1,234.5") == Decimal("1234.5")
    assert _parse_base_amount("1 234") == Decimal("1234")
    assert _parse_base_amount("92,5") == Decimal("92.5")
    assert _parse_base_amount("92人民币") == Decimal("92")
    assert _parse_base_amount("-5") == Decimal("5")  # sign dropped by the number pick
    assert _parse_base_amount("abc") is None
    assert _parse_base_amount("") is None


async def test_invalid_base_answer_reasks_then_records(cny_ledger):
    ask = await record_transaction_node(
        _state("4", {**_PENDING, "user_choice": None}, cny_ledger, asked=1, hitl_data=_PENDING)
    )
    r1 = await record_transaction_node(_state("不知道", ask["preliminary_data"], cny_ledger, asked=2,
                                              hitl_data=ask["preliminary_data"]))
    q = r1.get("pending_interrupt_reason") or ""
    assert "没认出金额" in q
    # the re-ask re-stashes the original amount for the next answer round
    assert r1["preliminary_data"]["orig_amount"] == "100"
    assert r1["preliminary_data"]["user_choice"] == "user_base"

    r2 = await record_transaction_node(_state(
        "85", {**_PENDING, "amount": 85}, cny_ledger, asked=2,
        hitl_data=r1["preliminary_data"],
    ))
    assert "已记录 expense" in r2["reply"]
    db = SessionLocal()
    try:
        tx = db.query(Transaction).filter(Transaction.user_id == _UID).one()
        assert float(tx.original_amount) == 100 and tx.currency == "HKD"
        assert float(tx.base_amount) == 85
    finally:
        db.close()
