from datetime import date
from decimal import Decimal
from typing import Optional

import structlog
from fastapi import APIRouter, Depends, Query
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database import get_db
from app.models.account import Account
from app.models.transaction import Transaction, TransactionType
from app.schemas.transaction import TransactionSummary
from app.services.jetson_monitor import get_jetson_stats

router = APIRouter(tags=["reports"])
logger = structlog.get_logger()


@router.get("/reports/summary", response_model=TransactionSummary)
def get_summary(
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    ledger_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    """Total income / expense / net in the base currency for a date range."""
    q = db.query(Transaction)
    if from_date:
        q = q.filter(Transaction.created_at >= from_date)
    if to_date:
        q = q.filter(Transaction.created_at <= to_date)
    if ledger_id:
        q = q.filter(Transaction.ledger_id == ledger_id)

    transactions = q.all()

    total_income = Decimal("0")
    total_expense = Decimal("0")

    for tx in transactions:
        if tx.type == TransactionType.income:
            total_income += tx.base_amount
        elif tx.type == TransactionType.expense:
            total_expense += tx.base_amount

    return TransactionSummary(
        base_currency=settings.BASE_CURRENCY,
        total_income=total_income,
        total_expense=total_expense,
        net=total_income - total_expense,
        transaction_count=len(transactions),
    )


@router.get("/reports/balance")
def get_balance(ledger_id: Optional[int] = None, db: Session = Depends(get_db)):
    """
    Per-account balance (income - expenses) in the base currency.
    Transfers are omitted from net balance calculation (they cancel out).
    Optionally filtered by ledger_id.
    """
    accounts = db.query(Account).all()
    result = []
    base_currency = settings.BASE_CURRENCY

    for account in accounts:
        income_q = (
            db.query(func.sum(Transaction.base_amount))
            .filter(
                Transaction.account_id == account.id,
                Transaction.type == TransactionType.income,
                *([Transaction.ledger_id == ledger_id] if ledger_id else []),
            )
            .scalar() or Decimal("0")
        )
        expense_q = (
            db.query(func.sum(Transaction.base_amount))
            .filter(
                Transaction.account_id == account.id,
                Transaction.type == TransactionType.expense,
                *([Transaction.ledger_id == ledger_id] if ledger_id else []),
            )
            .scalar() or Decimal("0")
        )
        transfer_in = (
            db.query(func.sum(Transaction.base_amount))
            .filter(
                Transaction.to_account_id == account.id,
                Transaction.type == TransactionType.transfer,
                *([Transaction.ledger_id == ledger_id] if ledger_id else []),
            )
            .scalar() or Decimal("0")
        )
        transfer_out = (
            db.query(func.sum(Transaction.base_amount))
            .filter(
                Transaction.account_id == account.id,
                Transaction.type == TransactionType.transfer,
                *([Transaction.ledger_id == ledger_id] if ledger_id else []),
            )
            .scalar() or Decimal("0")
        )

        balance = income_q - expense_q + transfer_in - transfer_out

        result.append(
            {
                "account_id": account.id,
                "account_name": account.name,
                "account_type": account.type,
                "default_currency": account.default_currency,
                "balance": float(balance),
                "balance_currency": base_currency,
            }
        )

    return result


@router.get("/reports/monthly")
def get_monthly(
    year: int = Query(..., ge=2000, le=2100),
    ledger_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    """Monthly income and expenses grouped by month for a given year, optionally per ledger."""
    q = db.query(Transaction).filter(
        Transaction.created_at >= date(year, 1, 1),
        Transaction.created_at < date(year + 1, 1, 1),
    )
    if ledger_id:
        q = q.filter(Transaction.ledger_id == ledger_id)
    transactions = q.all()

    monthly: dict[int, dict] = {
        m: {"month": m, "income": Decimal("0"), "expense": Decimal("0")}
        for m in range(1, 13)
    }

    for tx in transactions:
        m = tx.created_at.month
        if tx.type == TransactionType.income:
            monthly[m]["income"] += tx.base_amount
        elif tx.type == TransactionType.expense:
            monthly[m]["expense"] += tx.base_amount

    return {
        "year": year,
        "base_currency": settings.BASE_CURRENCY,
        "months": [
            {
                "month": v["month"],
                "income": float(v["income"]),
                "expense": float(v["expense"]),
                "net": float(v["income"] - v["expense"]),
            }
            for v in monthly.values()
        ],
    }


@router.get("/metrics/jetson")
def jetson_metrics():
    """Real-time Jetson Orin hardware statistics (CPU, GPU, temperature, RAM)."""
    return get_jetson_stats()
