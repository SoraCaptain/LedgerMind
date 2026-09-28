from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

import structlog
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database import get_db
from app.models.account import Account
from app.models.transaction import Transaction, TransactionType
from app.schemas.transaction import TransactionSummary
from app.services.account_balance import current_balance
from app.services.jetson_monitor import get_jetson_stats

router = APIRouter(tags=["reports"])
logger = structlog.get_logger()


@router.get("/reports/summary", response_model=TransactionSummary)
def get_summary(
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    ledger_id: Optional[int] = None,
    include_off_book: bool = Query(False, description="统计表外账户（公司卡/代付等）的交易"),
    db: Session = Depends(get_db),
):
    """Total income / expense / net in the base currency for a date range.
    Txns paying FROM off-book accounts are excluded unless include_off_book."""
    q = db.query(Transaction)
    if from_date:
        q = q.filter(Transaction.txn_date >= from_date)
    if to_date:
        # exclusive upper bound = next midnight, so same-day txns are included
        q = q.filter(Transaction.txn_date < to_date + timedelta(days=1))
    if ledger_id:
        q = q.filter(Transaction.ledger_id == ledger_id)
    if not include_off_book:
        q = (
            q.join(Account, Transaction.account_id == Account.id)
            .filter(Account.off_book.is_(False))
        )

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
def get_balance(
    ledger_id: Optional[int] = None,
    user_id: int = Query(1),
    db: Session = Depends(get_db),
):
    """
    Per-account current balance (opening balance + transaction flows) in each
    account's own default_currency, scoped to the given user's accounts.
    Optionally filtered by ledger_id.

    Note: opening balance and transaction flows are both denominated in the
    account's currency (flows convert per txn). Cross-currency totals should
    aggregate via base_amount, not by summing these values.
    """
    accounts = db.query(Account).filter(Account.user_id == user_id).all()
    result = []

    for account in accounts:
        balance = current_balance(db, account, ledger_id)

        result.append(
            {
                "account_id": account.id,
                "account_name": account.name,
                "account_type": account.type,
                "default_currency": account.default_currency,
                "balance": float(balance),
                "balance_currency": account.default_currency,
                "off_book": bool(account.off_book),
            }
        )

    return result


@router.get("/reports/monthly")
def get_monthly(
    year: int = Query(..., ge=2000, le=2100),
    ledger_id: Optional[int] = None,
    include_off_book: bool = Query(False, description="统计表外账户（公司卡/代付等）的交易"),
    db: Session = Depends(get_db),
):
    """Monthly income and expenses grouped by month for a given year, optionally
    per ledger. Off-book payer txns excluded unless include_off_book."""
    q = db.query(Transaction).filter(
        Transaction.txn_date >= date(year, 1, 1),
        Transaction.txn_date < date(year + 1, 1, 1),
    )
    if ledger_id:
        q = q.filter(Transaction.ledger_id == ledger_id)
    if not include_off_book:
        q = (
            q.join(Account, Transaction.account_id == Account.id)
            .filter(Account.off_book.is_(False))
        )
    transactions = q.all()

    monthly: dict[int, dict] = {
        m: {"month": m, "income": Decimal("0"), "expense": Decimal("0")}
        for m in range(1, 13)
    }

    for tx in transactions:
        m = tx.txn_date.month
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
