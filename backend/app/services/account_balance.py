"""Unified account balance computation.

``accounts.balance`` is the account's opening balance (plus legacy manual
adjustments written before adjustment txns existed — transactions never write
to it). ``current_balance`` combines that stored column with recorded
transaction flows — this is the single number users mean by "余额" and it must
be identical in API responses and agent tools. Everything is denominated in
the **account's own currency** (``accounts.default_currency``): flows convert
per txn (see :func:`transaction_flows`) so a JPY account in a CNY ledger
still balances in JPY.

Balance adjustments are recorded as ``type=adjustment`` transactions (category
「调整」, signed amounts) via :func:`record_balance_adjustment`; they flow into
``current_balance`` like any other txn and are reverted if the txn is deleted.
Adjustments are **account-scoped**: denominated in the account's own currency
with no conversion (``currency == base_currency`` == account currency) and
not attached to any ledger (``ledger_id`` is NULL).
"""

from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.account import Account
from app.models.balance_adjustment import BalanceAdjustment
from app.models.category import Category, CategoryType
from app.models.transaction import Transaction, TransactionType
from app.services.exchange_rate import get_rate
from app.services.proxy import proxy_settlement_window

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


def _live_rate(
    base: str, account_currency: str, rate_cache: dict[str, Decimal | None]
) -> Decimal:
    """Live (1h-cached) rate base→account_currency; raises ``ValueError``
    when it cannot be fetched."""
    if base not in rate_cache:
        fetched = get_rate(base, account_currency)
        rate_cache[base] = Decimal(str(fetched)) if fetched is not None else None
    rate = rate_cache[base]
    if rate is None:
        raise ValueError(
            f"Cannot fetch exchange rate {base}→{account_currency} "
            "needed to compute this account's amount"
        )
    return rate


def _converted_to_account_currency(
    txn: Transaction, account_currency: str, rate_cache: dict[str, Decimal | None]
) -> Decimal:
    """Txn amount in ``account_currency``: the recorded side whose currency
    matches, else ``base_amount`` converted with a live (1h-cached) rate."""
    if txn.currency and txn.currency.upper() == account_currency:
        return txn.original_amount
    if txn.base_currency and txn.base_currency.upper() == account_currency:
        return txn.base_amount
    rate = _live_rate(txn.base_currency.upper(), account_currency, rate_cache)
    return (txn.base_amount * rate).quantize(Decimal("0.0001"))


def _base_amount_in_account_currency(
    amount: Decimal, base_currency: str, account_currency: str,
    rate_cache: dict[str, Decimal | None],
) -> Decimal:
    """A derived stats-layer amount (proxy surplus/shortfall — no row of its
    own, so no original-currency side) denominated in ``base_currency``, in
    ``account_currency``. Same conversion branch as a txn's base fallback."""
    if base_currency.upper() == account_currency:
        return amount
    return (amount * _live_rate(base_currency.upper(), account_currency, rate_cache)).quantize(
        Decimal("0.0001")
    )


def transaction_flows(db: Session, account: Account, ledger_id: int | None = None) -> Decimal:
    """Net transaction flow for an account, in the **account's own currency**.

    income − expense + transfer_in − transfer_out + adjustment. Each txn
    contributes an amount converted to ``account.default_currency``
    (:func:`_converted_to_account_currency`). Mixing in the ledger
    currency instead would silently corrupt cross-currency account balances
    (a JPY account in a CNY ledger must not subtract CNY ``base_amount``
    numerals from a JPY balance).

    Adjustment amounts are signed (positive=increase, negative=decrease) and —
    being account-scoped with ``ledger_id IS NULL`` — are counted regardless
    of any ``ledger_id`` filter. When ``ledger_id`` is given, only
    transactions in that ledger are counted (plus adjustments).
    """
    account_currency = (account.default_currency or settings.BASE_CURRENCY).upper()
    rate_cache: dict[str, Decimal | None] = {}

    def _in_account_currency(txn: Transaction) -> Decimal:
        return _converted_to_account_currency(txn, account_currency, rate_cache)

    q = db.query(Transaction).filter(
        (Transaction.account_id == account.id) | (Transaction.to_account_id == account.id)
    )
    if ledger_id:
        # Adjustments are ledger-less account corrections — keep them under a
        # ledger-scoped view, else the account's true balance would silently
        # lose its adjustments.
        q = q.filter(
            (Transaction.ledger_id == ledger_id)
            | (Transaction.type == TransactionType.adjustment)
        )

    flows = Decimal("0")
    for txn in q.all():
        # conversion is computed per side: a pure inbound transfer with a
        # recorded to_amount must not fetch a rate its branch never uses
        if txn.account_id == account.id:
            amount = _in_account_currency(txn)
            flows += (
                amount
                if txn.type
                in (TransactionType.income, TransactionType.adjustment,
                    TransactionType.refund, TransactionType.proxy_in)
                else -amount
            )
        if txn.to_account_id == account.id and txn.type == TransactionType.transfer:
            # exact recorded destination amount when present, else converted
            flows += txn.to_amount if txn.to_amount is not None else _in_account_currency(txn)
    return flows


def account_flow_summary(db: Session, account: Account) -> dict:
    """Total income / total expense of an account, in the account's own currency.

    Same per-txn conversion as :func:`transaction_flows` — summing raw
    ``base_amount`` would add numerals of different ledger currencies
    together. Membership mirrors the stats口径 (AGENTS.md): income →
    total_income; expense → total_expense; refunds are never income and
    deduct from total_expense. Proxy legs' gross never enters either total;
    the DERIVED settlement does (PROXY_DESIGN §5.3): surplus joins
    total_income anchored on the crossing repayment leg's account, a closed
    advance's shortfall joins total_expense anchored on the advance's paying
    account. Transfers and adjustments are not part of these totals; off_book
    txns are included (account-centric view, like the balance). Raises
    ``ValueError`` when a needed exchange rate cannot be fetched.
    """
    account_currency = (account.default_currency or settings.BASE_CURRENCY).upper()
    rate_cache: dict[str, Decimal | None] = {}
    total_income = Decimal("0")
    total_expense = Decimal("0")
    txns = (
        db.query(Transaction)
        .filter(
            Transaction.user_id == account.user_id,
            Transaction.account_id == account.id,
            Transaction.type.in_(
                [TransactionType.income, TransactionType.expense, TransactionType.refund]
            ),
        )
        .all()
    )
    for txn in txns:
        amount = _converted_to_account_currency(txn, account_currency, rate_cache)
        if txn.type == TransactionType.income:
            total_income += amount
        elif txn.type == TransactionType.refund:
            total_expense -= amount
        else:
            total_expense += amount
    # proxy settlement (all-time, every ledger — account-centric like the
    # loop above): derived values anchor on their own leg's account, so a
    # repayment landing in another account adds nothing here
    surplus_rows, shortfall_rows = proxy_settlement_window(
        db, None, None, None, user_id=account.user_id
    )
    for leg, s_k in surplus_rows:
        if leg.account_id == account.id:
            total_income += _base_amount_in_account_currency(
                s_k, leg.base_currency, account_currency, rate_cache
            )
    for advance, gap in shortfall_rows:
        if advance.account_id == account.id:
            total_expense += _base_amount_in_account_currency(
                gap, advance.base_currency, account_currency, rate_cache
            )
    return {
        "currency": account_currency,
        "total_income": total_income.quantize(Decimal("0.01")),
        "total_expense": total_expense.quantize(Decimal("0.01")),
    }


def current_balance(db: Session, account: Account, ledger_id: int | None = None) -> Decimal:
    """Current balance of an account **in its own currency**: stored opening
    balance + transaction flows.

    ``accounts.balance`` holds the opening balance (and legacy pre-txn manual
    adjustments) in ``account.default_currency``; ``transaction_flows`` adds
    recorded income/expense/transfer/adjustment activity converted to the
    same currency. This is the unified balance users see as "余额".
    """
    return (account.balance or Decimal("0")) + transaction_flows(db, account, ledger_id)
