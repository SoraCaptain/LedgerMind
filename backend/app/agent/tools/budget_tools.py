"""Budget tools — set budget, get budget status, recommend category split."""

import json
from datetime import datetime, timedelta
from decimal import Decimal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.budget import Budget
from app.models.category import Category
from app.models.transaction import Transaction, TransactionType


def _get_session() -> Session:
    return SessionLocal()


@tool
def set_budget_tool(
    user_id: int,
    ledger_id: int,
    period: str,
    total_limit: float | None = None,
    per_category_limits: dict | None = None,
    config: RunnableConfig | None = None,
) -> str:
    """Set or update a monthly budget for a ledger.

    Args:
        user_id: The user's ID.
        ledger_id: The ledger's ID.
        period: The budget period in YYYYMM format.
        total_limit: Optional overall spending limit.
        per_category_limits: Optional dict of category name -> limit amount.
    """
    db = _get_session()
    try:
        existing = (
            db.query(Budget)
            .filter(
                Budget.user_id == user_id,
                Budget.ledger_id == ledger_id,
                Budget.period == period,
            )
            .first()
        )
        if existing:
            budget = existing
            if total_limit is not None:
                budget.total_limit = Decimal(str(total_limit))
            if per_category_limits is not None:
                budget.per_category_limits = per_category_limits
        else:
            budget = Budget(
                user_id=user_id,
                ledger_id=ledger_id,
                period=period,
                total_limit=Decimal(str(total_limit)) if total_limit is not None else None,
                per_category_limits=per_category_limits or {},
            )
            db.add(budget)

        db.commit()
        db.refresh(budget)
        return json.dumps({
            "ok": True,
            "budget_id": budget.id,
            "total_limit": float(budget.total_limit) if budget.total_limit else 0,
            "per_category_limits": budget.per_category_limits,
        })
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def get_budget_status_tool(
    user_id: int,
    ledger_id: int,
    period: str,
    config: RunnableConfig | None = None,
) -> str:
    """Get budget vs actual spending for a given period.

    Args:
        user_id: The user's ID.
        ledger_id: The ledger's ID.
        period: The budget period in YYYYMM format.
    """
    db = _get_session()
    try:
        budget = (
            db.query(Budget)
            .filter(
                Budget.user_id == user_id,
                Budget.ledger_id == ledger_id,
                Budget.period == period,
            )
            .first()
        )
        if not budget:
            return json.dumps({"no_budget": True, "period": period})

        year = int(period[:4])
        month = int(period[4:6])
        from calendar import monthrange
        end_day = monthrange(year, month)[1]
        start_dt = datetime(year, month, 1)
        end_dt = datetime(year, month, end_day, 23, 59, 59)

        txs = (
            db.query(Transaction)
            .filter(
                Transaction.ledger_id == ledger_id,
                Transaction.txn_date >= start_dt,
                Transaction.txn_date <= end_dt,
                Transaction.type == TransactionType.expense,
            )
            .all()
        )

        total_spent = sum(float(t.base_amount) for t in txs)

        # Per-category breakdown
        categories_data = []
        # 未分类 = NULL category (报告/预算同口径)；其它 is a real category
        cat_spending = {}
        for t in txs:
            cat_name = t.category.name if t.category else "未分类"
            cat_spending[cat_name] = cat_spending.get(cat_name, 0.0) + float(t.base_amount)

        cat_limits = budget.per_category_limits or {}
        for cat_name, spent in sorted(cat_spending.items(), key=lambda x: -x[1]):
            limit = float(cat_limits.get(cat_name, 0))
            pct = (spent / limit * 100) if limit > 0 else 0
            categories_data.append({
                "category": cat_name,
                "spent": round(spent, 2),
                "limit": round(limit, 2),
                "pct": round(pct, 1),
            })

        # Unbudgeted spending
        budgeted_cats = set(cat_limits.keys())
        unbudgeted = sum(v for k, v in cat_spending.items() if k not in budgeted_cats)

        total_limit = float(budget.total_limit) if budget.total_limit else 0
        remaining = total_limit - total_spent if total_limit > 0 else 0

        return json.dumps({
            "no_budget": False,
            "period": period,
            "total_limit": round(total_limit, 2),
            "total_spent": round(total_spent, 2),
            "remaining": round(remaining, 2),
            "categories": categories_data,
            "unbudgeted_spent": round(unbudgeted, 2),
        })
    except Exception as e:
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def get_budget_tool(
    user_id: int,
    ledger_id: int,
    period: str,
    config: RunnableConfig | None = None,
) -> str:
    """Get the budget for a specific period (delegates to get_budget_status_tool).

    Args:
        user_id: The user's ID.
        ledger_id: The ledger's ID.
        period: The budget period in YYYYMM format.
    """
    return get_budget_status_tool.invoke({
        "user_id": user_id, "ledger_id": ledger_id, "period": period,
    })


@tool
def recommend_category_split_tool(
    user_id: int,
    ledger_id: int,
    total_limit: float = 10000,
    config: RunnableConfig | None = None,
) -> str:
    """Recommend a budget split across categories based on past 90 days of spending habits.

    Args:
        user_id: The user's ID.
        ledger_id: The ledger's ID.
        total_limit: The total budget limit to split.
    """
    db = _get_session()
    try:
        cutoff = datetime.utcnow() - timedelta(days=90)
        txs = (
            db.query(Transaction)
            .filter(
                Transaction.ledger_id == ledger_id,
                Transaction.txn_date >= cutoff,
                Transaction.type == TransactionType.expense,
            )
            .all()
        )

        cat_spending = {}
        for t in txs:
            cat_name = t.category.name if t.category else "未分类"
            cat_spending[cat_name] = cat_spending.get(cat_name, 0.0) + float(t.base_amount)

        total_historical = sum(cat_spending.values())
        if total_historical == 0:
            return json.dumps({
                "recommended": {"未分类": total_limit},
                "note": "No spending history found — all budget allocated to '未分类'.",
            })

        recommended = {}
        for cat, amt in cat_spending.items():
            pct = amt / total_historical
            recommended[cat] = round(total_limit * pct, 2)

        # Sort by amount descending
        recommended = dict(sorted(recommended.items(), key=lambda x: -x[1]))

        return json.dumps({"recommended": recommended})
    except Exception as e:
        return json.dumps({"error": str(e)})
    finally:
        db.close()
