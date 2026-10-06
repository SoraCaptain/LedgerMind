"""Double-send duplicate detection — keyed on created_at proximity, NOT
same-day similarity. Morning/evening commute is same day, same fare, hours
apart and perfectly legal; a double-send is byte-identical and seconds apart."""

import json
from datetime import datetime, timedelta

import pytest

pytestmark = pytest.mark.asyncio

from app.agent.graphs.ledger_graph import record_transaction_node
from app.agent.tools.analysis_tools import find_duplicates_tool
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.transaction import Transaction, TransactionType


def _mk_account(name: str) -> int:
    db = SessionLocal()
    try:
        acc = Account(user_id=1, name=name, type=AccountType.cash, default_currency="CNY")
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


def _state(prelim: dict) -> dict:
    return {
        "text": "测试", "user_id": 1,
        "current_ledger_id": 1, "current_ledger_currency": "CNY",
        "current_ledger_name": "TestLedger", "has_any_ledger": True,
        "conversation_history": [], "retry_count": 0, "max_retries": 2,
        "asked_count": 0, "preliminary_data": prelim,
    }


def _dup_result(tx_id: int) -> dict:
    return json.loads(find_duplicates_tool.invoke({"tx_id": tx_id, "user_id": 1}))


def _mk_raw_txn(acc_id: int, title: str, created_at: datetime) -> int:
    db = SessionLocal()
    try:
        tx = Transaction(
            type=TransactionType.expense, user_id=1, ledger_id=1, account_id=acc_id,
            original_amount=8, currency="CNY", base_amount=8, base_currency="CNY",
            title=title, created_at=created_at, txn_date=created_at,
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)
        return tx.id
    finally:
        db.close()


async def test_double_send_flagged(db):
    """Recording the same message twice: the second reply warns, the first
    stays clean, and the tool pairs them."""
    acc = _mk_account("DF重复账户")
    try:
        prelim = {"type": "expense", "amount": 8, "currency": "CNY",
                  "account": "DF重复账户", "title": "DF地铁"}
        r1 = await record_transaction_node(_state(prelim))
        assert "已记录" in r1["reply"]
        assert "疑似重复" not in r1["reply"]

        r2 = await record_transaction_node(_state(dict(prelim)))
        assert "已记录" in r2["reply"]
        assert "疑似重复发送" in r2["reply"]

        sess = SessionLocal()
        try:
            rows = sess.query(Transaction).filter(Transaction.title == "DF地铁").order_by(Transaction.id).all()
        finally:
            sess.close()
        assert len(rows) == 2
        dups = _dup_result(rows[1].id)["duplicates"]
        assert [d["tx_id"] for d in dups] == [rows[0].id]
    finally:
        _rm_account(acc)


async def test_same_day_hours_apart_not_flagged(db):
    """The commute case: identical fare morning and evening, 10h apart."""
    acc = _mk_account("DF通勤账户")
    try:
        now = datetime.utcnow()
        morning = _mk_raw_txn(acc, "DF通勤", now - timedelta(hours=10))
        evening = _mk_raw_txn(acc, "DF通勤", now)
        assert _dup_result(evening)["duplicates"] == []
        assert _dup_result(morning)["duplicates"] == []
    finally:
        _rm_account(acc)


async def test_title_mismatch_not_flagged(db):
    """One character apart = two distinct purchases, not a double-send."""
    acc = _mk_account("DF改字账户")
    try:
        base = {"type": "expense", "amount": 30, "currency": "CNY", "account": "DF改字账户"}
        r1 = await record_transaction_node(_state({**base, "title": "DF咖啡A"}))
        r2 = await record_transaction_node(_state({**base, "title": "DF咖啡B"}))
        assert "已记录" in r1["reply"] and "已记录" in r2["reply"]
        assert "疑似重复" not in r2["reply"]
    finally:
        _rm_account(acc)


async def test_different_account_not_flagged(db):
    """Same everything but paid from another account = two purchases, not a
    double-send (a retried message always resolves the same account)."""
    acc_a = _mk_account("DF账户甲")
    acc_b = _mk_account("DF账户乙")
    try:
        now = datetime.utcnow()
        a = _mk_raw_txn(acc_a, "DF无题", now)
        b = _mk_raw_txn(acc_b, "DF无题", now)
        assert _dup_result(b)["duplicates"] == []
        assert _dup_result(a)["duplicates"] == []
    finally:
        _rm_account(acc_a)
        _rm_account(acc_b)


async def test_ownership_scoped(db):
    """Another user's tx_id is not visible through the check."""
    acc = _mk_account("DF越权账户")
    try:
        tx_id = _mk_raw_txn(acc, "DF越权", datetime.utcnow())
        r = json.loads(find_duplicates_tool.invoke({"tx_id": tx_id, "user_id": 999}))
        assert "error" in r
    finally:
        _rm_account(acc)
