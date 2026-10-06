"""Backdated multi-currency records convert at the rate of the day they
happened (ECB reference via frankfurter's dated endpoint), not today's.

Covers the three fetch points: the record/update tools' _compute_base
passthrough, and the record node's「②查实时汇率确认」mismatch branch —
which used to quote today's rate for yesterday's transaction."""

import json
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.agent.graphs.ledger_graph import record_transaction_node
from app.agent.tools import transactions_tools
from app.agent.tools.currencies_tools import historical_exchange_rate_tool
from app.agent.tools.transactions_tools import _compute_base, record_transaction, update_transaction
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User

_YESTERDAY = (datetime.utcnow() - timedelta(days=1)).date().isoformat()


def _mk_account(name: str, currency: str = "USD") -> int:
    db = SessionLocal()
    try:
        acc = Account(user_id=1, name=name, type=AccountType.cash, default_currency=currency)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc.id
    finally:
        db.close()


def _rm_account(acc_id: int) -> None:
    db = SessionLocal()
    try:
        acc = db.get(Account, acc_id)
        if acc:
            db.query(Transaction).filter(
                (Transaction.account_id == acc_id) | (Transaction.to_account_id == acc_id)
            ).delete(synchronize_session=False)
            db.delete(acc)
            db.commit()
    finally:
        db.close()


def _state(prelim: dict, **extra) -> dict:
    base = {
        "text": "测试", "user_id": 1,
        "current_ledger_id": 1, "current_ledger_currency": "CNY",
        "current_ledger_name": "TestLedger", "has_any_ledger": True,
        "conversation_history": [], "retry_count": 0, "max_retries": 2,
        "asked_count": 0, "preliminary_data": prelim,
    }
    base.update(extra)
    return base


def test_compute_base_manual_rate_wins(monkeypatch):
    monkeypatch.setattr(
        transactions_tools, "get_rate",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("manual rate must skip the fetch")),
    )
    rate, base = _compute_base(Decimal("100"), "USD", "CNY", Decimal("7"))
    assert rate == Decimal("7") and base == Decimal("700")


def test_compute_base_passes_on_date(monkeypatch):
    seen: list[str | None] = []

    def fake(frm, to, on_date=None):
        seen.append(on_date)
        return 7.8

    monkeypatch.setattr(transactions_tools, "get_rate", fake)
    rate, base = _compute_base(Decimal("100"), "USD", "CNY", None, _YESTERDAY)
    assert rate == Decimal("7.8") and base == Decimal("780.0")
    assert seen == [_YESTERDAY]


def test_compute_base_historical_miss_degrades_to_live(monkeypatch):
    calls: list[str | None] = []

    def fake(frm, to, on_date=None):
        calls.append(on_date)
        return None if on_date else 7.6

    monkeypatch.setattr(transactions_tools, "get_rate", fake)
    rate, _ = _compute_base(Decimal("100"), "USD", "CNY", None, _YESTERDAY)
    assert rate == Decimal("7.6")
    assert calls == [_YESTERDAY, None]  # historical tried first, then live


@pytest.mark.asyncio
async def test_record_tool_backdated_uses_historical(monkeypatch, db):
    """record_transaction with a past txn_date and no explicit rate fetches
    the dated rate; today's record keeps the live path."""
    acc = _mk_account("HR记录账户")
    seen: list[str | None] = []

    def fake(frm, to, on_date=None):
        seen.append(on_date)
        return 7.5

    monkeypatch.setattr(transactions_tools, "get_rate", fake)
    try:
        r = json.loads(record_transaction.invoke({
            "tx_type": "expense", "ledger_id": 1, "account_id": acc,
            "original_amount": 100, "currency": "USD", "user_id": 1,
            "title": "HR回补", "txn_date": _YESTERDAY,
        }))
        assert r.get("ok"), r
        assert seen == [_YESTERDAY]

        seen.clear()
        r2 = json.loads(record_transaction.invoke({
            "tx_type": "expense", "ledger_id": 1, "account_id": acc,
            "original_amount": 100, "currency": "USD", "user_id": 1,
            "title": "HR今记",
        }))
        assert r2.get("ok"), r2
        assert seen == [None]
    finally:
        _rm_account(acc)


@pytest.mark.asyncio
async def test_update_tool_backdated_uses_historical(monkeypatch, db):
    acc = _mk_account("HR更新账户")
    seen: list[str | None] = []

    def fake(frm, to, on_date=None):
        seen.append(on_date)
        return 7.4

    monkeypatch.setattr(transactions_tools, "get_rate", fake)
    try:
        created = json.loads(record_transaction.invoke({
            "tx_type": "expense", "ledger_id": 1, "account_id": acc,
            "original_amount": 100, "currency": "USD", "user_id": 1,
            "title": "HR待改", "txn_date": _YESTERDAY, "exchange_rate": 7.0,
        }))
        assert created.get("ok"), created

        seen.clear()
        # currency (re)supplied → rate re-derived, not reused — and a
        # backdated txn must re-derive at its own date
        updated = json.loads(update_transaction.invoke({
            "tx_id": created["tx_id"], "original_amount": 200, "currency": "USD", "user_id": 1,
        }))
        assert updated.get("ok"), updated
        assert seen == [_YESTERDAY]
    finally:
        _rm_account(acc)


@pytest.mark.asyncio
async def test_update_tool_same_call_date_fix_keys_on_new_date(monkeypatch, db):
    """A PUT that fixes the date AND recomputes must derive the rate at the
    NEW date, not the stale stored one."""
    acc = _mk_account("HR同改账户")
    seen: list[str | None] = []

    def fake(frm, to, on_date=None):
        seen.append(on_date)
        return 7.1

    monkeypatch.setattr(transactions_tools, "get_rate", fake)
    try:
        created = json.loads(record_transaction.invoke({
            "tx_type": "expense", "ledger_id": 1, "account_id": acc,
            "original_amount": 100, "currency": "USD", "user_id": 1,
            "title": "HR同改", "txn_date": "2026-09-01", "exchange_rate": 7.0,
        }))
        assert created.get("ok"), created

        seen.clear()
        updated = json.loads(update_transaction.invoke({
            "tx_id": created["tx_id"], "original_amount": 200, "currency": "USD",
            "txn_date": _YESTERDAY, "user_id": 1,
        }))
        assert updated.get("ok"), updated
        assert seen == [_YESTERDAY]  # not 2026-09-01
    finally:
        _rm_account(acc)


@pytest.mark.asyncio
async def test_node_switch_ledger_backdated_uses_historical(monkeypatch, db):
    """The ③ switch-ledger resume path records without an explicit rate —
    a backdated txn must convert at its own day's rate there too."""
    acc = _mk_account("HR切换账户")
    db2 = SessionLocal()
    try:
        jpy = Ledger(owner_id=1, name="HR日元账本", currency="JPY")
        db2.add(jpy)
        db2.commit()
        db2.refresh(jpy)
        prev_active = db2.get(User, 1).last_ledger_id
    finally:
        db2.close()

    from app.agent.graphs.nodes import transactions as txn_nodes
    seen: list[str | None] = []

    def fake(frm, to, on_date=None):
        seen.append(on_date)
        return 150.0

    # the record path converts via _compute_base — its get_rate resolves in
    # transactions_tools, not the node module
    monkeypatch.setattr(transactions_tools, "get_rate", fake)
    monkeypatch.setattr(txn_nodes, "get_rate", fake)
    try:
        r = await record_transaction_node(_state({
            "type": "expense", "amount": 100, "currency": "USD",
            "account": "HR切换账户", "title": "HR切换", "date": _YESTERDAY,
            "user_choice": "switch_ledger",
        }, asked_count=2, text="HR日元账本"))
        assert "已记录" in r["reply"]
        assert seen == [_YESTERDAY]
    finally:
        _rm_account(acc)
        db3 = SessionLocal()
        try:
            db3.query(Transaction).filter(Transaction.ledger_id == jpy.id).delete(synchronize_session=False)
            db3.delete(jpy)
            # the switch repointed the user's active ledger — restore it or
            # every later runtime test inherits a dangling last_ledger_id
            u = db3.get(User, 1)
            if u is not None:
                u.last_ledger_id = prev_active
            db3.commit()
        finally:
            db3.close()


@pytest.mark.asyncio
async def test_node_agent_rate_branch_backdated(monkeypatch, db):
    """The mismatch「②查实时汇率确认」branch quotes the dated rate for a
    backdated txn (it used to quote today's)."""
    acc = _mk_account("HR节点账户")
    from app.agent.graphs.nodes import transactions as txn_nodes

    seen: list[str | None] = []

    def fake(frm, to, on_date=None):
        seen.append(on_date)
        return 7.3

    monkeypatch.setattr(txn_nodes, "get_rate", fake)
    try:
        r = await record_transaction_node(_state({
            "type": "expense", "amount": 100, "currency": "USD",
            "account": "HR节点账户", "title": "HR节点", "date": _YESTERDAY,
        }, asked_count=2, text="2"))
        assert "7.3" in r["pending_interrupt_reason"]
        assert "确认" in r["pending_interrupt_reason"]
        assert seen == [_YESTERDAY]
    finally:
        _rm_account(acc)


@pytest.mark.asyncio
async def test_rest_create_backdated_uses_historical(client, db, monkeypatch):
    """POST /transactions with a past txn_date and no manual rate stores the
    day's rate (the AddTxDialog path: currency picker + date picker, no rate
    field)."""
    import app.routers.transactions as tx_router

    acc = client.post("/api/v1/accounts/", json={"name": "HR创建账户", "type": "cash", "default_currency": "USD"}).json()
    seen: list[str | None] = []

    def fake(frm, to, on_date=None):
        seen.append(on_date)
        return 7.05

    monkeypatch.setattr(tx_router, "get_rate", fake)
    resp = client.post("/api/v1/transactions/", json={
        "type": "expense", "ledger_id": 1, "account_id": acc["id"],
        "original_amount": "100", "currency": "USD",
        "title": "HR创建", "txn_date": _YESTERDAY,
    })
    assert resp.status_code == 201, resp.text
    assert seen == [_YESTERDAY]
    assert Decimal(str(resp.json()["exchange_rate"])) == Decimal("7.05")


@pytest.mark.asyncio
async def test_rest_update_recompute_keys_on_effective_date(client, db, monkeypatch):
    import app.routers.transactions as tx_router

    acc = client.post("/api/v1/accounts/", json={"name": "HR改账户", "type": "cash", "default_currency": "USD"}).json()
    created = client.post("/api/v1/transactions/", json={
        "type": "expense", "ledger_id": 1, "account_id": acc["id"],
        "original_amount": "100", "currency": "CNY",
        "title": "HR改", "txn_date": "2026-09-01",
    }).json()
    seen: list[str | None] = []

    def fake(frm, to, on_date=None):
        seen.append(on_date)
        return 7.2

    monkeypatch.setattr(tx_router, "get_rate", fake)
    # currency change forces re-derivation (stored rate is None) — the
    # same-call date fix must key it on the NEW date
    resp = client.put(f"/api/v1/transactions/{created['id']}", json={
        "original_amount": "200", "currency": "USD", "txn_date": _YESTERDAY,
    })
    assert resp.status_code == 200, resp.text
    assert seen == [_YESTERDAY]  # effective (new) date, not the stored 2026-09-01


@pytest.mark.asyncio
async def test_receipt_record_backdated_uses_historical(monkeypatch, db):
    """A receipt photographed days after the purchase is the archetypal
    backdated record — it must convert at the purchase day's rate."""
    from app.agent.graphs.nodes.receipts import _record_receipt_txn

    acc = _mk_account("HR票据账户", currency="JPY")
    seen: list[str | None] = []

    def fake(frm, to, on_date=None):
        seen.append(on_date)
        return 155.0

    monkeypatch.setattr(transactions_tools, "get_rate", fake)
    try:
        r = _record_receipt_txn(
            {"amount": 1000, "currency": "JPY", "type": "expense",
             "account": "HR票据账户", "title": "HR票据", "date": _YESTERDAY},
            {"user_id": 1, "image_path": None},
            1, "CNY",
        )
        assert "已从小票识别并记录" in str(r.get("reply", r))
        assert seen == [_YESTERDAY]
    finally:
        _rm_account(acc)


@pytest.mark.asyncio
async def test_historical_tool_wrapper(monkeypatch, db):
    from app.services import exchange_rate

    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda f, t, d=None: 7.2)
    ok = json.loads(historical_exchange_rate_tool.invoke({
        "from_currency": "usd", "to_currency": "hkd", "on_date": _YESTERDAY,
    }))
    assert ok == {"from_currency": "USD", "to_currency": "HKD", "on_date": _YESTERDAY, "rate": 7.2}

    exchange_rate.clear_cache()  # same key would be served from the 1h cache
    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda f, t, d=None: None)
    err = json.loads(historical_exchange_rate_tool.invoke({
        "from_currency": "USD", "to_currency": "HKD", "on_date": _YESTERDAY,
    }))
    assert "error" in err
