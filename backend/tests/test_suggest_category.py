"""History-based category prefill / warning-list ranking for the record flow.

Strong title/merchant patterns (≥3 occurrences, clear winner) auto-fill the
category with a disclosure line; weak ones only re-order the unmatched-category
warning list. Income records never draw from the expense pool."""

import json
from datetime import datetime, timedelta

import pytest

pytestmark = pytest.mark.asyncio

from app.agent.graphs.ledger_graph import record_transaction_node
from app.agent.tools.analysis_tools import suggest_category_tool
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.category import Category, CategoryType
from app.models.transaction import Transaction, TransactionType
from app.services.suggestions import strong_suggestion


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


def _ensure_category(name: str) -> tuple[int, bool]:
    db = SessionLocal()
    try:
        existing = db.query(Category).filter(Category.user_id == 1, Category.name == name).first()
        if existing:
            return existing.id, False
        cat = Category(user_id=1, name=name, type=CategoryType.expense)
        db.add(cat)
        db.commit()
        db.refresh(cat)
        return cat.id, True
    finally:
        db.close()


def _rm_category(cat_id: int) -> None:
    db = SessionLocal()
    try:
        cat = db.get(Category, cat_id)
        if cat:
            db.query(Transaction).filter(Transaction.category_id == cat_id).delete(synchronize_session=False)
            db.delete(cat)
            db.commit()
    finally:
        db.close()


def _mk_hist_txn(acc_id: int, cat_id: int, title: str, days_ago: float, amount: int, merchant: str | None = None) -> None:
    db = SessionLocal()
    try:
        when = datetime.utcnow() - timedelta(days=days_ago)
        db.add(Transaction(
            type=TransactionType.expense, user_id=1, ledger_id=1, account_id=acc_id,
            original_amount=amount, currency="CNY", base_amount=amount, base_currency="CNY",
            title=title, merchant=merchant, category_id=cat_id, created_at=when, txn_date=when,
        ))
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


def _recorded_cat_id(title: str) -> int | None:
    db = SessionLocal()
    try:
        tx = (
            db.query(Transaction)
            .filter(Transaction.title == title)
            .order_by(Transaction.id.desc())
            .first()
        )
        return tx.category_id if tx else None
    finally:
        db.close()


async def test_strong_prefill_unstated(db):
    """'SC午餐' with no stated category → history fills SC餐饮, disclosed."""
    acc = _mk_account("SC账户")
    cat, created = _ensure_category("SC餐饮")
    try:
        for i in range(5):
            _mk_hist_txn(acc, cat, "SC午餐", days_ago=i + 1, amount=30 + i)
        r = await record_transaction_node(_state({
            "type": "expense", "amount": 99, "currency": "CNY",
            "account": "SC账户", "title": "SC午餐",
        }))
        assert "· SC餐饮 ·" in r["reply"]
        assert "按历史记为「SC餐饮」" in r["reply"]
        assert _recorded_cat_id("SC午餐") == cat
    finally:
        _rm_account(acc)
        if created:
            _rm_category(cat)


async def test_no_history_stays_uncategorized(db):
    acc = _mk_account("SC无史账户")
    try:
        r = await record_transaction_node(_state({
            "type": "expense", "amount": 99, "currency": "CNY",
            "account": "SC无史账户", "title": "SC无史",
        }))
        assert "· 未分类 ·" in r["reply"]
        assert "按历史" not in r["reply"]
        assert "⚠️" not in r["reply"]
    finally:
        _rm_account(acc)


async def test_weak_match_ranks_warning_list(db):
    """1 occurrence (< strong threshold) keeps 未分类 but puts SC甲 first."""
    acc = _mk_account("SC弱配账户")
    cat_a, created_a = _ensure_category("SC甲")
    cat_b, created_b = _ensure_category("SC乙")
    try:
        _mk_hist_txn(acc, cat_a, "SC弱配", days_ago=2, amount=30)
        r = await record_transaction_node(_state({
            "type": "expense", "amount": 99, "currency": "CNY",
            "category": "SC不存在XYZ", "account": "SC弱配账户", "title": "SC弱配",
        }))
        assert "已记为「未分类」" in r["reply"]
        avail = r["reply"].split("可用分类：", 1)[1].split("\n", 1)[0]
        assert avail.split("、", 1)[0] == "SC甲"
    finally:
        _rm_account(acc)
        if created_a:
            _rm_category(cat_a)
        if created_b:
            _rm_category(cat_b)


async def test_strong_prefill_stated_disclosed(db):
    """Stated-but-unresolved category + strong history → history wins, both
    facts disclosed in one line."""
    acc = _mk_account("SC已言账户")
    cat, created = _ensure_category("SC言餐饮")
    try:
        for i in range(3):
            _mk_hist_txn(acc, cat, "SC言题", days_ago=i + 1, amount=40 + i)
        r = await record_transaction_node(_state({
            "type": "expense", "amount": 99, "currency": "CNY",
            "category": "SC不存在XYZ", "account": "SC已言账户", "title": "SC言题",
        }))
        assert "分类「SC不存在XYZ」未匹配到，按历史记为「SC言餐饮」" in r["reply"]
        assert "已记为「未分类」" not in r["reply"]
        assert _recorded_cat_id("SC言题") == cat
    finally:
        _rm_account(acc)
        if created:
            _rm_category(cat)


async def test_income_not_prefilled(db):
    """Expense history must not prefill an income record."""
    acc = _mk_account("SC收入账户")
    cat, created = _ensure_category("SC收餐饮")
    try:
        for i in range(3):
            _mk_hist_txn(acc, cat, "SC收入题", days_ago=i + 1, amount=50 + i)
        r = await record_transaction_node(_state({
            "type": "income", "amount": 99, "currency": "CNY",
            "account": "SC收入账户", "title": "SC收入题",
        }))
        assert "· 未分类 ·" in r["reply"]
        assert "按历史" not in r["reply"]
    finally:
        _rm_account(acc)
        if created:
            _rm_category(cat)


async def test_income_stated_unmatched_keeps_warning(db):
    """Regression: the expense-only suggestion guard must not swallow the
    unmatched-category warning — income/transfer records still surface it."""
    acc = _mk_account("SC收入警账户")
    try:
        r = await record_transaction_node(_state({
            "type": "income", "amount": 99, "currency": "CNY",
            "category": "SC不存在XYZ", "account": "SC收入警账户", "title": "SC收入警",
        }))
        assert "⚠️ 分类「SC不存在XYZ」未匹配到" in r["reply"]
        assert "已记为「未分类」" in r["reply"]
        assert "按历史" not in r["reply"]
    finally:
        _rm_account(acc)


async def test_merchant_arm_prefills(db):
    """The or_ match: history keyed by merchant fills a record whose title
    has never been seen."""
    acc = _mk_account("SC商账户")
    cat, created = _ensure_category("SC商餐饮")
    try:
        for i in range(3):
            _mk_hist_txn(acc, cat, "SC旧题", days_ago=i + 1, amount=70 + i, merchant="SC星巴克")
        r = await record_transaction_node(_state({
            "type": "expense", "amount": 99, "currency": "CNY",
            "account": "SC商账户", "title": "SC新题", "merchant": "SC星巴克",
        }))
        assert "按历史记为「SC商餐饮」" in r["reply"]
        assert _recorded_cat_id("SC新题") == cat
    finally:
        _rm_account(acc)
        if created:
            _rm_category(cat)


def test_strong_suggestion_tie_is_not_strong():
    """A 3-vs-3 tie means the title maps to two categories — no auto-fill."""
    assert strong_suggestion([(1, "甲", 3), (2, "乙", 3)]) is False
    assert strong_suggestion([(1, "甲", 4), (2, "乙", 3)]) is True
    assert strong_suggestion([(1, "甲", 2)]) is False
    assert strong_suggestion([]) is False


async def test_tool_wrapper(db):
    acc = _mk_account("SC工具账户")
    cat, created = _ensure_category("SC具餐饮")
    try:
        for i in range(3):
            _mk_hist_txn(acc, cat, "SC具题", days_ago=i + 1, amount=60 + i)
        r = json.loads(suggest_category_tool.invoke({
            "user_id": 1, "ledger_id": 1, "title": "SC具题",
        }))
        assert r["suggestions"][0]["category"] == "SC具餐饮"
        assert r["suggestions"][0]["count"] == 3
        assert r["strong"] is True

        empty = json.loads(suggest_category_tool.invoke({
            "user_id": 1, "ledger_id": 1, "title": None, "merchant": None,
        }))
        assert empty["suggestions"] == [] and empty["strong"] is False
    finally:
        _rm_account(acc)
        if created:
            _rm_category(cat)
