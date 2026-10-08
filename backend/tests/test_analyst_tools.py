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
    list_transactions_tool,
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


def test_monthly_summary_null_category_is_weifenlei(db):
    """回归（chat #800）：分析总结把 NULL 分类交易归入「其它」行，与追问
    「其它包括哪些」（仅真实其它分类）口径不一致。NULL 必须单列「未分类」。"""
    acc = _mk_account("AT未分类账户")
    cat_other = _ensure_category("其它AT")
    last_month = _last_month()
    try:
        m = _month_bounds(last_month)
        _mk_txn(acc, cat_other, m[0] + timedelta(days=1), 200)
        _mk_txn(acc, None, m[0] + timedelta(days=2), 19457)  # NULL → 未分类，绝不进其它
        r = json.loads(monthly_summary_tool.invoke(
            {"user_id": 1, "ledger_id": 1, "month": last_month}))
        by_name = {g["name"]: g for g in r["groups"]}
        assert by_name["其它AT"]["amount"] == 200.0
        assert by_name["未分类"]["amount"] == 19457.0
    finally:
        _cleanup_all((acc,), (cat_other,))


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


# ── list_transactions_tool (明细列举 — the anti-hallucination source) ─────

def test_list_transactions_bound_to_analyst():
    from app.agent.tools.analysis_tools import READONLY_ANALYSIS_TOOLS
    assert list_transactions_tool in READONLY_ANALYSIS_TOOLS


def test_list_transactions_by_category_name(db):
    """其它 = 真实其它分类（不含 NULL）；未分类 = NULL 桶；他账分类与表外账户不混入。"""
    acc = _mk_account("LT正常")
    off = _mk_account("LT表外", off_book=True)
    cat_other = _ensure_category("其它")
    cat_food = _ensure_category("饮食LT")
    base = datetime.utcnow()
    try:
        _mk_txn(acc, cat_other, base - timedelta(days=1), 10, merchant="甲")
        _mk_txn(acc, None, base - timedelta(days=2), 20)          # 未分类：NULL 桶
        _mk_txn(acc, cat_food, base - timedelta(days=3), 30)       # 别的分类
        _mk_txn(off, cat_other, base - timedelta(days=1), 40)      # 表外 → 排除

        r = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "category": "其它",
        }))
        assert "error" not in r
        assert r["count"] == 1
        assert r["transactions"][0]["amount"] == 10.0
        assert r["transactions"][0]["category"] == "其它"

        r1 = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "category": "未分类",
        }))
        assert r1["count"] == 1 and r1["transactions"][0]["amount"] == 20.0
        assert r1["transactions"][0]["category"] == "未分类"

        r2 = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "category": "饮食lt",  # CI 精确匹配
        }))
        assert r2["count"] == 1 and r2["transactions"][0]["amount"] == 30.0
    finally:
        _cleanup_all([acc, off], [cat_other, cat_food])


def test_list_transactions_by_account(db):
    """点名账户 = 钻取该账户：表外账户也返回行（off_book=true）；
    未点名账户时表外照旧排除（报表口径）；未知账户 fail loud。"""
    acc = _mk_account("LT账户A")
    off = _mk_account("LT表外账户", off_book=True)
    cat = _ensure_category("饮食账户")
    base = datetime.utcnow()
    try:
        _mk_txn(acc, cat, base - timedelta(days=1), 10)
        _mk_txn(off, cat, base - timedelta(days=2), 20, merchant="LT表外商户")   # 表外

        # 点名表外账户：行必须回来，否则「统计是否包括X」会被答成"没有记录"
        r = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "account": "LT表外账户",
        }))
        assert "error" not in r
        assert r["count"] == 1
        assert r["transactions"][0]["amount"] == 20.0
        assert r["transactions"][0]["off_book"] is True

        # 点名在簿账户：只回该账户
        r1 = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "account": "LT账户A",
        }))
        assert r1["count"] == 1
        assert r1["transactions"][0]["amount"] == 10.0
        assert r1["transactions"][0]["off_book"] is False

        # 未点名：表外排除（报表口径）
        r2 = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "limit": 50,
        }))
        assert all(t["merchant"] != "LT表外商户" for t in r2["transactions"])

        r3 = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "account": "不存在的账户LT",
        }))
        assert "error" in r3 and "不存在的账户LT" in r3["error"]
        assert "LT账户A" in r3["available"]
    finally:
        _cleanup_all([acc, off], [cat])


def test_list_transactions_window_and_limit(db):
    acc = _mk_account("LT窗口")
    cat = _ensure_category("饮食窗口")
    try:
        for i, d in enumerate(["2026-09-30", "2026-10-01", "2026-10-05", "2026-10-06"]):
            _mk_txn(acc, cat, datetime.fromisoformat(d), 100 + i)
        # 闭区间 [10-01, 10-05]，两端都含
        r = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "category": "饮食窗口",
            "from_date": "2026-10-01", "to_date": "2026-10-05",
        }))
        assert r["count"] == 2
        assert {t["date"] for t in r["transactions"]} == {"2026-10-01", "2026-10-05"}
        # 无过滤时最新在前 + limit 生效
        r2 = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "limit": 1,
        }))
        assert r2["count"] == 1 and r2["transactions"][0]["date"] == "2026-10-06"
    finally:
        _cleanup_all([acc], [cat])


def test_list_transactions_unknown_category_fails_loud(db):
    acc = _mk_account("LT未知")
    cat = _ensure_category("饮食未知")
    try:
        _mk_txn(acc, cat, datetime.utcnow(), 9.9)
        r = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "category": "根本不存在的分类",
        }))
        # fail fast：列可用分类，绝不静默空表（空表会被 LLM 当成"没有"再编）
        assert "error" in r
        assert "根本不存在的分类" in r["error"]
        assert "饮食未知" in r["available"]
    finally:
        _cleanup_all([acc], [cat])


def test_list_transactions_edge_branches(db):
    """其它不存在 → fail loud；未分类无同名分类也匹配 NULL；limit<=0 钉到 1；from>to 空窗。"""
    # 前提自证：user 1 无「其它」分类，否则 fail-loud 断言失去意义
    d0 = SessionLocal()
    try:
        assert d0.query(Category).filter(Category.user_id == 1, Category.name == "其它").count() == 0
    finally:
        d0.close()
    acc = _mk_account("LT边界")
    cat = _ensure_category("饮食边界")
    base = datetime.utcnow()
    try:
        _mk_txn(acc, None, base - timedelta(days=1), 7)           # 未分类
        _mk_txn(acc, cat, base - timedelta(days=2), 8)
        # 用户无「其它」分类 → 不再静默匹配 NULL，fail loud 列可用分类
        r = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "category": "其它",
        }))
        assert "error" in r and "饮食边界" in r["available"]

        # 未分类 = NULL 桶，不依赖同名分类存在
        r1 = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "category": "未分类",
        }))
        assert "error" not in r1
        assert r1["count"] == 1 and r1["transactions"][0]["amount"] == 7.0

        r2 = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1, "limit": 0,
        }))
        assert r2["count"] == 1  # clamp 到 1，不是 0 行也不是全量

        r3 = json.loads(list_transactions_tool.invoke({
            "user_id": 1, "ledger_id": 1,
            "from_date": "2026-10-10", "to_date": "2026-10-01",
        }))
        assert r3["count"] == 0
    finally:
        _cleanup_all([acc], [cat])
