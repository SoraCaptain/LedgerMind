"""Unified account balance computation.

``accounts.balance`` is the account's opening balance plus manual adjustments
(transactions never write to it). ``current_balance`` combines that stored
column with recorded transaction flows — this is the single number users mean
by "余额" and it must be identical in API responses and agent tools.
"""

from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.transaction import Transaction, TransactionType


def transaction_flows(db: Session, account_id: int, ledger_id: int | None = None) -> Decimal:
    """Net transaction flow for an account: income − expense + transfer_in − transfer_out.

    All sums are in the base currency (``Transaction.base_amount``). When
    ``ledger_id`` is given, only transactions in that ledger are counted.
    """
    income = (
        db.query(func.sum(Transaction.base_amount))
        .filter(
            Transaction.account_id == account_id,
            Transaction.type == TransactionType.income,
            *([Transaction.ledger_id == ledger_id] if ledger_id else []),
        )
        .scalar()
        or Decimal("0")
    )
    expense = (
        db.query(func.sum(Transaction.base_amount))
        .filter(
            Transaction.account_id == account_id,
            Transaction.type == TransactionType.expense,
            *([Transaction.ledger_id == ledger_id] if ledger_id else []),
        )
        .scalar()
        or Decimal("0")
    )
    transfer_in = (
        db.query(func.sum(Transaction.base_amount))
        .filter(
            Transaction.to_account_id == account_id,
            Transaction.type == TransactionType.transfer,
            *([Transaction.ledger_id == ledger_id] if ledger_id else []),
        )
        .scalar()
        or Decimal("0")
    )
    transfer_out = (
        db.query(func.sum(Transaction.base_amount))
        .filter(
            Transaction.account_id == account_id,
            Transaction.type == TransactionType.transfer,
            *([Transaction.ledger_id == ledger_id] if ledger_id else []),
        )
        .scalar()
        or Decimal("0")
    )

    return income - expense + transfer_in - transfer_out


def current_balance(db: Session, account: Account, ledger_id: int | None = None) -> Decimal:
    """Current balance of an account: stored opening/adjustment balance + transaction flows.

    ``accounts.balance`` holds the opening balance and manual adjustments;
    ``transaction_flows`` adds recorded income/expense/transfer activity.
    This is the unified balance users see as "余额".
    """
    return (account.balance or Decimal("0")) + transaction_flows(db, account.id, ledger_id)
