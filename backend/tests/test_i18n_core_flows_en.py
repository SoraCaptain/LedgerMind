"""Slice-4 EN migration (I18N_DESIGN.md): query/report/budget/manage/
accounts/ledgers + runtime fallbacks render English when reply_lang="en",
and Chinese byte-for-byte as before otherwise.

Node-level tests follow tests/test_query_account_balance.py: direct async
node invocation with a dedicated user seeded via SessionLocal + explicit
cleanup (nodes open their own SessionLocal sessions on the same StaticPool
connection — the transactional `db` fixture must not interleave).
"""

from decimal import Decimal

import pytest

from app.agent.graphs.ledger_graph import (
    budget_node,
    create_account_node,
    create_ledger_node,
    delete_ledger_node,
    query_transactions_node,
    report_period_node,
    report_summary_node,
    tool_node,
    update_or_delete_node,
)
from app.agent.graphs.nodes.txn_flows import _transfer_sides_flow
from app.agent.runtime import LedgerGraphRuntime
from app.database import SessionLocal
from app.models.account import Account
from app.models.budget import Budget
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType
from app.models.user import User

pytestmark = pytest.mark.asyncio

_UID = 904  # dedicated user; cleaned up in _cleanup


def _cleanup():
    db = SessionLocal()
    try:
        db.query(Transaction).filter(Transaction.user_id == _UID).delete(synchronize_session=False)
        db.query(Account).filter(Account.user_id == _UID).delete(synchronize_session=False)
        db.query(Category).filter(Category.user_id == _UID).delete(synchronize_session=False)
        db.query(Budget).filter(Budget.user_id == _UID).delete(synchronize_session=False)
        db.query(Ledger).filter(Ledger.owner_id == _UID).delete(synchronize_session=False)
        db.query(User).filter(User.id == _UID).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _mk_user_ledger(name: str = "Daily", currency: str = "HKD") -> int:
    db = SessionLocal()
    try:
        if not db.get(User, _UID):
            db.add(User(id=_UID, phone="+90400000000", base_currency=currency))
            db.commit()
        led = Ledger(owner_id=_UID, name=name, currency=currency)
        db.add(led)
        db.commit()
        db.refresh(led)
        return led.id
    finally:
        db.close()


def _mk_account(name: str, currency: str = "HKD") -> None:
    db = SessionLocal()
    try:
        db.add(Account(user_id=_UID, name=name, type="cash",
                       default_currency=currency, balance=Decimal("0")))
        db.commit()
    finally:
        db.close()


def _mk_expense(ledger_id: int, amount: str, title: str, currency: str = "HKD") -> int:
    db = SessionLocal()
    try:
        acc = db.query(Account).filter(Account.user_id == _UID).first()
        tx = Transaction(
            type=TransactionType.expense, ledger_id=ledger_id, user_id=_UID,
            account_id=acc.id if acc else None, title=title,
            original_amount=Decimal(amount), currency=currency,
            exchange_rate=None, base_amount=Decimal(amount), base_currency=currency,
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)
        return tx.id
    finally:
        db.close()


def _state(intent: str, prelim: dict | None = None, ledger_id: int | None = None,
           currency: str = "HKD", **extra) -> dict:
    s = {
        "text": "en test", "user_id": _UID,
        "current_ledger_id": ledger_id, "current_ledger_currency": currency,
        "current_ledger_name": "Daily", "has_any_ledger": True,
        "conversation_history": [], "asked_count": 0,
        "intent": intent, "preliminary_data": prelim or {},
    }
    s.update(extra)
    return s


async def test_en_query_header_and_rows():
    _cleanup()
    led = _mk_user_ledger()
    _mk_account("Alipay")
    tx_id = _mk_expense(led, "45", "lunch")
    try:
        r = await query_transactions_node(_state(
            "query_transactions", {"type": "expense", "limit": 10}, led, reply_lang="en"))
        assert r["reply"].startswith("📋 recent 1 transactions:"), r["reply"]
        assert "lunch" in r["reply"] and f"#{tx_id}" in r["reply"]
        assert "笔" not in r["reply"] and "最近" not in r["reply"]
    finally:
        _cleanup()


async def test_zh_query_header_unchanged():
    _cleanup()
    led = _mk_user_ledger()
    _mk_account("Alipay")
    _mk_expense(led, "45", "lunch")
    try:
        r = await query_transactions_node(_state(
            "query_transactions", {"type": "expense", "limit": 10}, led, reply_lang="zh"))
        assert r["reply"].startswith("📋 最近 1 笔交易："), r["reply"]
    finally:
        _cleanup()


async def test_en_report_summary_lines():
    _cleanup()
    led = _mk_user_ledger()
    _mk_account("Alipay")
    _mk_expense(led, "100", "groceries")
    try:
        r = await report_summary_node(_state(
            "report_summary", {"period": "month"}, led, reply_lang="en",
            text="this month's summary"))
        lines = r["reply"].split("\n")
        assert lines[0] == "📊 This month's summary", r["reply"]
        assert lines[1] == "💰 Income: 0.00 HKD"
        assert lines[2] == "💸 Expense: 100.00 HKD"
        assert lines[3] == "📈 Net: -100.00 HKD"
        assert lines[4] == "📝 1 transactions"
        assert "收入" not in r["reply"]
    finally:
        _cleanup()


async def test_en_report_period_title_and_categories():
    _cleanup()
    led = _mk_user_ledger()
    _mk_account("Alipay")
    _mk_expense(led, "88", "dinner")
    try:
        r = await report_period_node(_state(
            "report_period", {"type": "monthly", "period": "202508"}, led,
            reply_lang="en", text="august 2025 report"))
        assert "📊 2025-8 monthly report" in r["reply"], r["reply"]
        assert "📂 Spending by category:" in r["reply"]
        assert "Income:" in r["reply"] and "共" not in r["reply"]
    finally:
        _cleanup()


async def test_en_budget_set_and_status():
    _cleanup()
    led = _mk_user_ledger()
    period = "202508"
    try:
        r = await budget_node(_state("budget_set", {"period": period, "total_limit": 3000},
                                     led, reply_lang="en"))
        assert r["reply"] == f"✅ Budget set for {period}: total 3,000 HKD", r["reply"]
        r2 = await budget_node(_state("budget_status", {"period": period}, led, reply_lang="en"))
        assert r2["reply"].startswith(f"📊 {period} budget status"), r2["reply"]
        assert "Total:" in r2["reply"] and "Remaining:" in r2["reply"]
    finally:
        _cleanup()


async def test_en_create_account_hitl_and_created():
    _cleanup()
    try:
        r = await create_account_node(_state("create_account", {}, reply_lang="en"))
        assert r["pending_interrupt_reason"] == (
            "What should the new account be called, and in which currency? e.g. \"CMB HKD\"")
        r2 = await create_account_node(_state(
            "create_account", {"name": "Alipay", "currency": "CNY"}, reply_lang="en"))
        assert r2["reply"].startswith("✅ Account 'Alipay' created (currency: CNY"), r2["reply"]
        assert "已创建" not in r2["reply"]
    finally:
        _cleanup()


async def test_en_ledger_lifecycle_hitl_confirm_delete():
    _cleanup()
    try:
        r = await create_ledger_node(_state("create_ledger", {"name": "Trip"}, reply_lang="en"))
        assert r["pending_interrupt_reason"] == (
            "Which currency does \"Trip\" use? Give a 3-letter code, e.g. HKD / CNY / USD / JPY")
        r2 = await create_ledger_node(_state(
            "create_ledger", {"name": "Trip", "currency": "JPY"}, reply_lang="en"))
        assert r2["reply"].startswith("✅ Ledger [Trip] (JPY) created"), r2["reply"]
        assert r2["current_ledger_name"] == "Trip"

        # delete: confirm round in EN, then yes executes
        r3 = await delete_ledger_node(_state(
            "delete_ledger", {"target_name": "Trip"}, reply_lang="en", text="delete ledger Trip"))
        assert r3["pending_interrupt_reason"] == (
            "Delete ledger [Trip] (JPY)? This is irreversible. Reply yes to confirm / no to cancel"), \
            r3["pending_interrupt_reason"]
        r4 = await delete_ledger_node(_state(
            "delete_ledger", {"target_name": "Trip"}, reply_lang="en", text="yes", asked_count=1))
        assert r4["reply"] == "🗑️ Deleted ledger [Trip] (JPY)"
    finally:
        _cleanup()


async def test_zh_ledger_delete_confirm_unchanged():
    _cleanup()
    _mk_user_ledger("日常", "HKD")
    try:
        r = await delete_ledger_node(_state(
            "delete_ledger", {"target_name": "日常"}, reply_lang="zh", text="删除账本 日常"))
        assert r["pending_interrupt_reason"] == (
            "确认删除账本 [日常] (HKD)吗？此操作不可恢复。回复 yes 确认 / no 取消")
    finally:
        _cleanup()


async def test_en_update_delete_transaction():
    _cleanup()
    led = _mk_user_ledger()
    _mk_account("Alipay")
    tx_id = _mk_expense(led, "12", "taxi")
    try:
        r = await update_or_delete_node(_state(
            "update_or_delete_transaction", {"action": "delete", "tx_id": tx_id},
            led, reply_lang="en"))
        assert r["reply"] == f"✅ Deleted transaction #{tx_id}", r["reply"]

        tx2 = _mk_expense(led, "15", "bus")
        r2 = await update_or_delete_node(_state(
            "update_or_delete_transaction",
            {"action": "update", "tx_id": tx2, "updates": {"notes": "hi"}},
            led, reply_lang="en"))
        assert r2["reply"] == f"✅ Updated transaction #{tx2}", r2["reply"]
    finally:
        _cleanup()


async def test_en_tool_node_switch_ledger_and_help():
    _cleanup()
    _mk_user_ledger("Daily", "HKD")
    led2 = _mk_user_ledger("Travel", "JPY")
    try:
        r = await tool_node(_state(
            "switch_ledger", {"target_name": "Travel"}, led2, reply_lang="en"))
        assert r["reply"] == "✅ Switched to [Travel] (JPY)", r["reply"]
        assert r["current_ledger_name"] == "Travel"

        r2 = await tool_node(_state("help", {}, reply_lang="en"))
        assert r2["reply"].startswith("🤖 Record: \"expense dining 50 HKD Alipay\"")
        assert "记账" not in r2["reply"]

        r3 = await tool_node(_state("query_ledger_currency", {"target_name": "Travel"},
                                    led2, reply_lang="en"))
        assert r3["reply"].startswith("💱 Ledger [Travel] uses JPY"), r3["reply"]
        assert "Other ledgers: Daily (HKD)" in r3["reply"]
    finally:
        _cleanup()


async def test_en_transfer_sides_flow_asks():
    """Cross-currency transfer sub-flow: menu + fill asks render EN (lang
    comes from the state the record node passes through)."""
    _cleanup()
    try:
        from types import SimpleNamespace
        from_account = SimpleNamespace(name="HSBC")
        to_account = SimpleNamespace(name="WeChat")
        state = {"reply_lang": "en", "asked_count": 0, "user_id": _UID}
        data = {"type": "transfer", "amount": "5000"}
        res, _amt, _cur = _transfer_sides_flow(
            state, data, from_account, to_account, Decimal("5000"),
            "HKD", "HKD", "CNY", stated_currency=False,
        )
        assert res["pending_interrupt_reason"] == (
            "Is \"5000\" the outgoing or incoming side?\n"
            "① Expense: 5000 HKD out (HSBC debited)\n"
            "② Income: 5000 CNY received (WeChat credited)\n"
            "Then tell me the other side's amount"), res["pending_interrupt_reason"]
        assert res["interrupt_payload"]["options"][0]["label"] == "① Expense/out 5000 HKD"

        res2, _a, _c = _transfer_sides_flow(
            state, {"type": "transfer", "amount": None, "to_amount": "5000"},
            from_account, to_account, Decimal("5000"), "HKD", "HKD", "CNY",
            stated_currency=False,
        )
        assert res2["pending_interrupt_reason"] == (
            "Received 5000 CNY (WeChat credited). How much went out (HKD)?")
    finally:
        _cleanup()


async def test_en_runtime_walk_notes():
    """Suspend/restore/desc notes render EN from the parked state's language."""
    rt = LedgerGraphRuntime()  # bare — note builders never touch self.app
    walk_state = {"reply_lang": "en",
                  "preliminary_data": {"chunk_keys": ["2026-09", "2026-10", "2026-11"],
                                       "chunk_index": 0}}
    assert rt._walk_desc(walk_state) == "chunk 2026-09 (1/3)"
    rt._set_pending("1", walk_state, "parse_statement", "q")
    rt._suspend_pending("1", rt._pop_pending("1"))
    note = rt._reattach_suspended("1")
    assert note == '\n\n✅ Back to the reconciliation (chunk 2026-09 (1/3)) — reply "continue" to keep going.'

    zh_state = {"reply_lang": "zh",
                "preliminary_data": {"chunk_keys": ["2026-09"], "chunk_index": 0}}
    assert rt._walk_desc(zh_state) == "2026-09 块（1/1）"


async def test_en_runtime_fallbacks_via_tr():
    from app.agent.i18n import tr
    # rt.* keys ride the same parity guarantees; spot-render the turn entry
    assert tr("en", "rt.provide_more") == "Please provide more information."
    assert tr("zh", "rt.done") == "完成。"
