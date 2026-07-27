"""Habit profile tool — lazy SQL aggregation over past N days."""

import json
from datetime import datetime, timedelta
from decimal import Decimal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.agent.config import settings as agent_settings
from app.database import SessionLocal
from app.models.transaction import Transaction, TransactionType


def _sess() -> Session:
    return SessionLocal()


@tool
def get_habit_profile_tool(user_id: int, ledger_id: int, category_id: int | None = None, config: RunnableConfig | None = None) -> str:
    """
    Get the spending habit profile for a user in a given ledger — most-used accounts per category,
    average spending amounts, and common merchants.
    """
    db = _sess()
    try:
        lookback = datetime.utcnow() - timedelta(days=agent_settings.habit_lookback_days)

        q = db.query(Transaction).filter(
            Transaction.user_id == user_id,
            Transaction.ledger_id == ledger_id,
            Transaction.type == TransactionType.expense,
            Transaction.created_at >= lookback,
        )
        if category_id:
            q = q.filter(Transaction.category_id == category_id)

        txs = q.all()

        # Aggregate: category → {account, avg_amount, merchant, count}
        from collections import defaultdict
        habits = defaultdict(lambda: {"count": 0, "total": Decimal("0"), "accounts": defaultdict(int), "merchants": defaultdict(int)})

        for tx in txs:
            cat_key = str(tx.category_id or "none")
            habits[cat_key]["count"] += 1
            habits[cat_key]["total"] += tx.original_amount
            if tx.account_id:
                habits[cat_key]["accounts"][str(tx.account_id)] += 1
            if tx.merchant:
                habits[cat_key]["merchants"][tx.merchant] += 1

        result = {}
        for cat_key, h in habits.items():
            top_account = max(h["accounts"], key=h["accounts"].get) if h["accounts"] else None
            top_merchant = max(h["merchants"], key=h["merchants"].get) if h["merchants"] else None
            avg = float(h["total"] / h["count"]) if h["count"] > 0 else 0
            result[cat_key] = {
                "count": h["count"],
                "avg_amount": round(avg, 2),
                "top_account_id": int(top_account) if top_account else None,
                "top_merchant": top_merchant,
            }

        return json.dumps(result, ensure_ascii=False, default=str)
    finally:
        db.close()
