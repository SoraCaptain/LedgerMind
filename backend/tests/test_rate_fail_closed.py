"""Rate-fetch failure must fail closed everywhere.

_compute_base raises RateFetchError when the dated fetch AND the live
fetch both miss — a silent 1.0 conversion used to write wrong base_amount
into every agent record path (record node execute round, receipt record,
statement 补记, update re-derivation). REST's twin raises 503; the agent
twin now refuses with an actionable reply. Covers the unit contract, the
record node's execute round (agent_rate resume shape, no parked rate),
and the update tool's currency-change re-derivation.
"""

import json
from decimal import Decimal

import pytest

import app.agent.tools.transactions_tools as tt
from app.agent.graphs.nodes.transactions import record_transaction_node
from app.agent.tools.transactions_tools import update_transaction
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.transaction import Transaction

UID = 1
TITLE = "汇率失败测试"


def _mk_account(name):
    db = SessionLocal()
    try:
        acc = Account(user_id=UID, name=name, type=AccountType.bank,
                      default_currency="CNY")
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc.id
    finally:
        db.close()


def _cleanup(acc_ids):
    db = SessionLocal()
    try:
        db.query(Transaction).filter(
            Transaction.user_id == UID,
            (Transaction.title == TITLE)
            | (Transaction.account_id.in_(acc_ids))
        ).delete(synchronize_session=False)
        db.query(Account).filter(Account.id.in_(acc_ids)).delete(
            synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _state(prelim: dict, **extra) -> dict:
    s = {
        "text": "测试", "user_id": UID,
        "current_ledger_id": 1, "current_ledger_currency": "CNY",
        "current_ledger_name": "TestLedger", "has_any_ledger": True,
        "conversation_history": [], "retry_count": 0, "max_retries": 2,
        "asked_count": 0, "preliminary_data": prelim,
    }
    s.update(extra)
    return s


def _no_rate(monkeypatch):
    monkeypatch.setattr(tt, "get_rate", lambda *a, **k: None)


def test_compute_base_raises_when_both_fetches_miss(monkeypatch):
    _no_rate(monkeypatch)
    with pytest.raises(tt.RateFetchError) as ei:
        tt._compute_base(Decimal("10"), "USD", "CNY")
    assert "USD→CNY" in str(ei.value)
    assert (ei.value.currency, ei.value.ledger_currency) == ("USD", "CNY")


def test_compute_base_historical_miss_degrades_to_live(monkeypatch):
    calls = []

    def fake_rate(cur, base, on_date=None):
        calls.append(on_date)
        return 7.8 if on_date is None else None

    monkeypatch.setattr(tt, "get_rate", fake_rate)
    rate, base = tt._compute_base(Decimal("10"), "USD", "CNY", None, "2026-09-01")
    assert rate == Decimal("7.8") and base == Decimal("78.0")
    assert calls == ["2026-09-01", None]     # dated first, live fallback second


def test_compute_base_manual_and_same_currency_skip_fetch(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no fetch expected")

    monkeypatch.setattr(tt, "get_rate", boom)
    assert tt._compute_base(Decimal("10"), "CNY", "CNY") == (None, Decimal("10"))
    assert tt._compute_base(Decimal("10"), "USD", "CNY", Decimal("7")) == \
        (Decimal("7"), Decimal("70"))


async def test_record_node_refuses_without_rate(monkeypatch):
    _no_rate(monkeypatch)
    acc_id = _mk_account("RT汇率账户")
    try:
        # agent_rate resume shape: menu ② was answered, no exchange_rate
        # parked → the execute round re-derives → both fetches miss
        r = await record_transaction_node(_state({
            "type": "expense", "amount": 10, "currency": "USD",
            "account": "RT汇率账户", "title": TITLE, "user_choice": "agent_rate",
        }, text="yes", asked_count=2))
        assert "无法获取 USD→CNY 汇率" in r["reply"], r
        assert "没有记录" in r["reply"]
        db = SessionLocal()
        try:
            assert db.query(Transaction).filter(
                Transaction.user_id == UID, Transaction.title == TITLE).count() == 0
        finally:
            db.close()
    finally:
        _cleanup([acc_id])


def test_update_tool_currency_change_refuses_without_rate(monkeypatch):
    _no_rate(monkeypatch)
    acc_id = _mk_account("RT汇率账户2")
    db = SessionLocal()
    tx_id = None
    try:
        tx = Transaction(
            user_id=UID, ledger_id=1, account_id=acc_id, type="expense",
            original_amount=Decimal("10"), currency="CNY",
            base_amount=Decimal("10"), base_currency="CNY", title=TITLE)
        db.add(tx)
        db.commit()
        db.refresh(tx)
        tx_id = tx.id
    finally:
        db.close()
    try:
        r = json.loads(update_transaction.invoke(
            {"tx_id": tx_id, "currency": "USD", "user_id": UID}))
        assert not r.get("ok")
        assert "无法获取 USD→CNY 汇率" in r.get("error", ""), r
        db = SessionLocal()
        try:
            fresh = db.get(Transaction, tx_id)
            # the currency mutation precedes the rate call — rollback must
            # have reverted it, base untouched
            assert fresh.currency == "CNY"
            assert fresh.base_amount == Decimal("10")
        finally:
            db.close()
    finally:
        _cleanup([acc_id])
