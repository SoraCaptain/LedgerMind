"""Analysis tool units — calculator grammar, month aggregation, comparison,
run-rate forecast against budgets, recurring-payment cadence."""

import json
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.agent.tools.analysis_tools import (
    _month_bounds,
    compare_periods_tool,
    find_recurring_tool,
    monthly_summary_tool,
    spend_forecast_tool,
)
from app.agent.tools.utility_tools import calculator_tool
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.transaction import Transaction, TransactionType


# ── calculator ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("expr,want", [
    ("128*0.85", "108.80"),
    ("(30+60)/4", "22.5"),
    ("100/3", "33.33333333333333333333333333"),
    ("-5+3", "-2"),
])
def test_calculator_valid(expr, want):
    r = json.loads(calculator_tool.invoke({"expression": expr}))
    assert "error" not in r
    assert Decimal(r["result"]) == Decimal(want)


@pytest.mark.parametrize("expr", [
    "__import__('os')", "1+", "abc", "", "2**3", "1==1", "a+b", "1/0",
])
def test_calculator_rejects(expr):
    r = json.loads(calculator_tool.invoke({"expression": expr}))
    assert "error" in r


def test_month_bounds():
    assert _month_bounds("202610") == (datetime(2026, 10, 1), datetime(2026, 11, 1))
    assert _month_bounds("202612") == (datetime(2026, 12, 1), datetime(2027, 1, 1))
    with pytest.raises(ValueError):
        _month_bounds("2026-10")


# ── data-backed tools (shared fixture helpers) ─────────────────────────────

def _mk_account(name: str, off_book: bool = False) -> int:
    db = SessionLocal()
    try:
        acc = Account(user_id=1, name=name, type=AccountType.cash,
                      default_currency="CNY", off_book=off_book)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc.id
    finally:
        db.close()


def _rm_accounts(*acc_ids: int) -> None:
    db = SessionLocal()
    try:
        for acc_id in acc_ids:
            db.query(Transaction).filter(
                (Transaction.account_id == acc_id) | (Transaction.to_account_id == acc_id)
            ).delete(synchronize_session=False)
            acc = db.get(Account, acc_id)
            if acc:
                db.delete(acc)
        db.commit()
    finally:
        db.close()


def _ensure_category(name: str) -> int:
    db = SessionLocal()
    try:
        existing = db.query(Category).filter(Category.user_id == 1, Category.name == name).first()
        if existing:
            return existing.id
        cat = Category(user_id=1, name=name, type=CategoryType.expense)
        db.add(cat)
        db.commit()
        db.refresh(cat)
        return cat.id
    finally:
        db.close()


def _rm_categories(*cat_ids: int) -> None:
    db = SessionLocal()
    try:
        for cat_id in cat_ids:
            db.query(Transaction).filter(Transaction.category_id == cat_id).delete(synchronize_session=False)
            cat = db.get(Category, cat_id)
            if cat:
                db.delete(cat)
        db.commit()
    finally:
        db.close()


def _mk_txn(acc_id: int, cat_id: int | None, when: datetime, amount: float,
            tx_type: TransactionType = TransactionType.expense,
            merchant: str | None = None) -> None:
    db = SessionLocal()
    try:
        db.add(Transaction(
            type=tx_type, user_id=1, ledger_id=1, account_id=acc_id,
            original_amount=amount, currency="CNY", base_amount=amount, base_currency="CNY",
            category_id=cat_id, merchant=merchant, txn_date=when, created_at=when,
        ))
        db.commit()
    finally:
        db.close()


def _cleanup_all(acc_ids, cat_ids):
    _rm_accounts(*acc_ids)
    _rm_categories(*cat_ids)


def _last_month() -> str:
    return (datetime.utcnow().replace(day=1) - timedelta(days=1)).strftime("%Y%m")


def _this_month() -> str:
    return datetime.utcnow().strftime("%Y%m")


def test_monthly_summary_groups_and_off_book(db):
    acc = _mk_account("AT甲账户")
    off = _mk_account("AT公司卡", off_book=True)
    cat_a = _ensure_category("AT餐饮")
    cat_b = _ensure_category("AT交通")
    last_month = _last_month()
    try:
        m = _month_bounds(last_month)
        _mk_txn(acc, cat_a, m[0] + timedelta(days=2), 100)
        _mk_txn(acc, cat_a, m[0] + timedelta(days=3), 50)
        _mk_txn(acc, cat_b, m[0] + timedelta(days=4), 30)
        _mk_txn(acc, cat_a, m[0] + timedelta(days=5), 200, TransactionType.income)
        _mk_txn(off, cat_a, m[0] + timedelta(days=6), 999)  # off-book: excluded

        r = json.loads(monthly_summary_tool.invoke(
            {"user_id": 1, "ledger_id": 1, "month": last_month}))
        assert r["currency"] == "CNY"
        assert r["expense_total"] == 180.0
        assert r["income_total"] == 200.0
        assert r["count"] == 4
        assert r["off_book_expense"] == 999.0
        by_name = {g["name"]: g for g in r["groups"]}
        assert by_name["AT餐饮"]["amount"] == 150.0 and by_name["AT餐饮"]["count"] == 2
        assert by_name["AT交通"]["amount"] == 30.0
    finally:
        _cleanup_all((acc, off), (cat_a, cat_b))


def test_compare_periods_deltas(db):
    acc = _mk_account("AT对比账户")
    cat = _ensure_category("AT对比类")
    last_month = _last_month()
    try:
        a, b = _month_bounds(last_month)
        _mk_txn(acc, cat, a + timedelta(days=1), 100)
        _mk_txn(acc, cat, b + timedelta(days=1), 250)  # careful: b = THIS month start
        r = json.loads(compare_periods_tool.invoke(
            {"user_id": 1, "ledger_id": 1, "month_a": last_month, "month_b": _this_month()}))
        row = next(x for x in r["rows"] if x["name"] == "AT对比类")
        assert row["a"] == 100.0
        assert row["delta"] == 150.0
        assert row["pct"] == 150.0
    finally:
        _cleanup_all((acc,), (cat,))


def test_spend_forecast_against_budget(db):
    acc = _mk_account("AT预测账户")
    cat = _ensure_category("AT预测类")
    this_month = _this_month()
    db2 = SessionLocal()
    try:
        db2.add(Budget(user_id=1, ledger_id=1, period=this_month,
                       total_limit=Decimal("1000"), per_category_limits={"AT预测类": 100}))
        db2.commit()
        now = datetime.utcnow()
        _mk_txn(acc, cat, now - timedelta(days=1), 60)  # this month, on-book

        r = json.loads(spend_forecast_tool.invoke({"user_id": 1, "ledger_id": 1}))
        row = next(x for x in r["categories"] if x["name"] == "AT预测类")
        expected_fc = 60 / max(1, now.day) * r["days_in_month"]
        assert row["spent"] == 60.0
        assert row["forecast"] == round(expected_fc, 2)
        assert row["overspend_risk"] == (expected_fc > 100)
        assert r["total"]["budget"] == 1000.0
        assert r["total"]["overspend_risk"] == (r["total"]["forecast"] > 1000)
    finally:
        _cleanup_all((acc,), (cat,))
        db3 = SessionLocal()
        try:
            db3.query(Budget).filter(Budget.period == this_month, Budget.ledger_id == 1).delete()
            db3.commit()
        finally:
            db3.close()


def test_find_recurring_cadence(db):
    acc = _mk_account("AT订阅账户")
    cat = _ensure_category("AT订阅类")
    now = datetime.utcnow()
    try:
        for i in range(3):  # monthly cadence, stable price
            _mk_txn(acc, cat, now - timedelta(days=30 * (3 - i)), 25.0, merchant="AT视频")
        # daily coffee: gaps too short — must NOT qualify
        for i in range(3):
            _mk_txn(acc, cat, now - timedelta(days=3 - i), 15.0, merchant="AT咖啡")
        # price drift beyond 10% — must NOT qualify
        for i, amt in enumerate([10.0, 10.0, 20.0]):
            _mk_txn(acc, cat, now - timedelta(days=30 * (2 - i)), amt, merchant="AT漂移")

        r = json.loads(find_recurring_tool.invoke({"user_id": 1, "ledger_id": 1}))
        names = {x["merchant"] for x in r["recurring"]}
        assert "AT视频" in names
        assert "AT咖啡" not in names
        assert "AT漂移" not in names
        vid = next(x for x in r["recurring"] if x["merchant"] == "AT视频")
        assert vid["count"] == 3 and vid["median_amount"] == 25.0
    finally:
        _cleanup_all((acc,), (cat,))
