"""Unified account balance computation.

``accounts.balance`` is the account's opening balance (plus legacy manual
adjustments written before adjustment txns existed — transactions never write
to it). ``current_balance`` combines that stored column with recorded
transaction flows — this is the single number users mean by "余额" and it must
be identical in API responses and agent tools.

Balance adjustments are recorded as ``type=adjustment`` transactions (category
「调整」, signed amounts) via :func:`record_balance_adjustment`; they flow into
``current_balance`` like any other txn and are reverted if the txn is deleted.
Adjustments are **account-scoped**: denominated in the account's own currency
with no conversion (``currency == base_currency`` == account currency) and
not attached to any ledger (``ledger_id`` is NULL).
"""

from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.account import Account
from app.models.balance_adjustment import BalanceAdjustment
from app.models.category import Category, CategoryType
from app.models.transaction import Transaction, TransactionType

#: Per-user category name used for balance-adjustment txns.
ADJUSTMENT_CATEGORY_NAME = "调整"


def get_or_create_adjustment_category(db: Session, user_id: int) -> Category:
    """Return the user's 「调整」 category, creating it (type=adjustment) if missing."""
    cat = db.query(Category).filter(
        Category.user_id == user_id,
        Category.name == ADJUSTMENT_CATEGORY_NAME,
    ).first()
    if cat is None:
        cat = Category(user_id=user_id, name=ADJUSTMENT_CATEGORY_NAME, type=CategoryType.adjustment)
        db.add(cat)
        db.flush()
    return cat


def record_balance_adjustment(
    db: Session,
    *,
    account: Account,
    delta: Decimal,
    reason: str | None = None,
    adjusted_by: str = "manual",
) -> dict:
    """Record a balance adjustment as an ``adjustment`` transaction + audit row.

    The delta is denominated in the **account's own currency** — no exchange
    rate is involved: the txn stores ``currency = base_currency =
    account.default_currency`` with ``original_amount = base_amount = delta``.
    The adjustment is account-scoped and belongs to no ledger: ``ledger_id``
    is NULL, regardless of which ledger is active. ``accounts.balance`` is
    NOT modified — the delta reaches the visible balance through
    ``transaction_flows`` and is reverted automatically if the txn is deleted.

    Adds (and flushes, no commit) a ``Transaction`` and a ``BalanceAdjustment``
    audit row whose previous/new snapshots are *visible* balances.
    Raises ``ValueError`` on a zero delta — always **before** any rows are
    added, so callers don't need to roll back on that error.
    """
    if delta == 0:
        raise ValueError("Adjustment delta must be non-zero")

    # The adjustment fixes what the user sees for THIS account: it is
    # denominated in the account's own currency (a 日元 account adjusts in
    # JPY) and is not attached to any ledger.
    txn_currency = (account.default_currency or settings.BASE_CURRENCY).upper()

    category = get_or_create_adjustment_category(db, account.user_id)

    visible_before = current_balance(db, account)
    visible_after = visible_before + delta

    txn = Transaction(
        type=TransactionType.adjustment,
        user_id=account.user_id,
        ledger_id=None,
        category_id=category.id,
        account_id=account.id,
        original_amount=delta,
        currency=txn_currency,
        exchange_rate=None,
        base_amount=delta,
        base_currency=txn_currency,
        foreign_currency=None,
        foreign_currency_rate=None,
        title="余额调整",
        description=reason,
    )
    db.add(txn)

    audit = BalanceAdjustment(
        user_id=account.user_id,
        account_id=account.id,
        amount=delta,
        previous_balance=visible_before,
        new_balance=visible_after,
        reason=reason,
        adjusted_by=adjusted_by,
    )
    db.add(audit)
    db.flush()

    return {
        "transaction": txn,
        "audit": audit,
        "previous_balance": visible_before,
        "new_balance": visible_after,
        "currency": txn_currency,
    }


def transaction_flows(db: Session, account_id: int, ledger_id: int | None = None) -> Decimal:
    """Net transaction flow for an account: income − expense + transfer_in − transfer_out + adjustment.

    All sums are in the base currency (``Transaction.base_amount``). Adjustment
    amounts are signed (positive=increase, negative=decrease) and — being
    account-scoped with ``ledger_id IS NULL`` — are counted regardless of any
    ``ledger_id`` filter. When ``ledger_id`` is given, only transactions in
    that ledger are counted.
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

    # Adjustments are account-level corrections (ledger_id IS NULL) — count
    # them even under a ledger-scoped view, otherwise the account's true
    # balance would silently lose its adjustments.
    adjustment = (
        db.query(func.sum(Transaction.base_amount))
        .filter(
            Transaction.account_id == account_id,
            Transaction.type == TransactionType.adjustment,
        )
        .scalar()
        or Decimal("0")
    )

    return income - expense + transfer_in - transfer_out + adjustment


def current_balance(db: Session, account: Account, ledger_id: int | None = None) -> Decimal:
    """Current balance of an account: stored opening balance + transaction flows.

    ``accounts.balance`` holds the opening balance (and legacy pre-txn manual
    adjustments); ``transaction_flows`` adds recorded
    income/expense/transfer/adjustment activity. This is the unified balance
    users see as "余额".
    """
    return (account.balance or Decimal("0")) + transaction_flows(db, account.id, ledger_id)
