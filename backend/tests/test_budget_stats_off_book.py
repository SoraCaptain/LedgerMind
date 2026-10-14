"""P3-5 D4 — budget 工具改走共享 expense_breakdown：off-book 支出排除。

回归契约：off-book 账户（公司卡/代付）的支出不计入用户个人预算——与
reports/analyst 同口径（AGENTS.md：excluded from income/expense stats）。
historical bug：off-book 特性只落到 reports/analyst，budget 工具一直把
公司卡支出烧进用户预算。
"""

import json
from datetime import datetime, timedelta
from decimal import Decimal

from app.agent.tools.budget_tools import get_budget_status_tool, recommend_category_split_tool
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.transaction import Transaction, TransactionType


def _last_month() -> str:
    return (datetime.utcnow().replace(day=1) - timedelta(days=1)).strftime("%Y%m")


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


def _mk_txn(acc_id: int, cat_id: int | None, when: datetime, amount: float) -> None:
    db = SessionLocal()
    try:
        db.add(Transaction(
            type=TransactionType.expense, user_id=1, ledger_id=1, account_id=acc_id,
            original_amount=amount, currency="CNY", base_amount=amount, base_currency="CNY",
            category_id=cat_id, txn_date=when, created_at=when,
        ))
        db.commit()
    finally:
        db.close()


def _mk_budget(period: str, limits: dict) -> None:
    db = SessionLocal()
    try:
        db.add(Budget(user_id=1, ledger_id=1, period=period,
                      per_category_limits=limits))
        db.commit()
    finally:
        db.close()


def _cleanup(acc_ids, cat_ids, period: str | None = None):
    db = SessionLocal()
    try:
        if period is not None:
            db.query(Budget).filter(Budget.user_id == 1, Budget.period == period).delete(
                synchronize_session=False)
        for acc_id in acc_ids:
            db.query(Transaction).filter(Transaction.account_id == acc_id).delete(
                synchronize_session=False)
            acc = db.get(Account, acc_id)
            if acc:
                db.delete(acc)
        for cat_id in cat_ids:
            db.query(Transaction).filter(Transaction.category_id == cat_id).delete(
                synchronize_session=False)
            cat = db.get(Category, cat_id)
            if cat:
                db.delete(cat)
        db.commit()
    finally:
        db.close()


def test_budget_status_excludes_off_book():
    period = _last_month()
    acc = _mk_account("BS个人卡")
    off = _mk_account("BS公司卡", off_book=True)
    cat = _ensure_category("BS餐饮")
    m = datetime.utcnow().replace(day=1) - timedelta(days=1)
    _mk_budget(period, {"BS餐饮": 500})
    try:
        _mk_txn(acc, cat, m.replace(day=2), 100)
        _mk_txn(off, cat, m.replace(day=3), 999)  # off-book：不烧预算
        _mk_txn(acc, None, m.replace(day=4), 50)  # NULL → 未分类

        r = json.loads(get_budget_status_tool.invoke(
            {"user_id": 1, "ledger_id": 1, "period": period}))
        assert r.get("no_budget") is False, r
        assert r["total_spent"] == 150.0
        by_cat = {c["category"]: c for c in r["categories"]}
        assert by_cat["BS餐饮"]["spent"] == 100.0
        assert by_cat["未分类"]["spent"] == 50.0
    finally:
        _cleanup((acc, off), (cat,), period)


def test_budget_recommend_excludes_off_book():
    acc = _mk_account("BR个人卡")
    off = _mk_account("BR公司卡", off_book=True)
    cat = _ensure_category("BR餐饮")
    when = datetime.utcnow() - timedelta(days=10)
    try:
        _mk_txn(acc, cat, when, 300)
        _mk_txn(off, cat, when, 700)  # off-book：不进习惯拆分

        r = json.loads(recommend_category_split_tool.invoke(
            {"user_id": 1, "ledger_id": 1, "total_limit": 1000}))
        rec = r["recommended"]
        assert rec.get("BR餐饮") == 1000.0  # 全部预算归个人支出，公司卡被排除
    finally:
        _cleanup((acc, off), (cat,))
