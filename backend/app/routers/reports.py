from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import get_current_user
from app.database import get_db
from app.models.account import Account
from app.models.transaction import Transaction, TransactionType
from app.models.user import User
from app.schemas.transaction import TransactionSummary, TransactionSummaryByCurrency
from app.services.account_balance import current_balance
from app.services.exchange_rate import get_rate
from app.services.jetson_monitor import get_jetson_stats
from app.services.refunds import refunds_by_original_window
from app.services.proxy import proxy_settlement_window

router = APIRouter(tags=["reports"])
logger = structlog.get_logger()


@router.get("/reports/summary", response_model=TransactionSummaryByCurrency)
def get_summary(
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    ledger_id: Optional[int] = None,
    include_off_book: bool = Query(False, description="统计表外账户（公司卡/代付等）的交易"),
    display_currency: Optional[str] = Query(
        None,
        min_length=3,
        max_length=3,
        description="折算到该货币显示（按 frankfurter 最新汇率）；缺省 = 按账本货币分组返回",
    ),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Income / expense / net grouped by transactions.base_currency (the ledger
    currency the txn was booked in); with ledger_id there is exactly one group.
    With display_currency all groups are converted into that one currency using
    live rates (display-time conversion, not the booked rates) and a single
    merged group is returned.
    Txns paying FROM off-book accounts are excluded unless include_off_book."""
    # refunds net against their ORIGINAL's window/payer (restatement): they
    # re-enter below via refunds_by_original_window, not the own-date path
    q = db.query(Transaction).filter(
        Transaction.user_id == user.id,
        Transaction.type != TransactionType.refund,
    )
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

    totals: dict[str, dict[str, Decimal | int]] = {}
    for tx in q.all():
        g = totals.setdefault(
            tx.base_currency,
            {"income": Decimal("0"), "expense": Decimal("0"), "count": 0},
        )
        g["count"] += 1
        if tx.type == TransactionType.income:
            g["income"] += tx.base_amount
        elif tx.type == TransactionType.expense:
            g["expense"] += tx.base_amount

    for tx in refunds_by_original_window(
        db,
        from_date,
        (to_date + timedelta(days=1)) if to_date else None,
        None if include_off_book else False,
        user_id=user.id,
        ledger_id=ledger_id,
    ):
        g = totals.setdefault(
            tx.base_currency,
            {"income": Decimal("0"), "expense": Decimal("0"), "count": 0},
        )
        g["count"] += 1
        g["expense"] -= tx.base_amount

    # proxy settlement (PROXY_DESIGN §5): surplus joins income on the crossing
    # repayment leg's currency, shortfall joins expense on the advance's
    # currency — derived values, so they add no transaction_count
    surplus_rows, shortfall_rows = proxy_settlement_window(
        db,
        from_date,
        (to_date + timedelta(days=1)) if to_date else None,
        None if include_off_book else False,
        user_id=user.id,
        ledger_id=ledger_id,
    )
    for leg, s_k in surplus_rows:
        g = totals.setdefault(
            leg.base_currency,
            {"income": Decimal("0"), "expense": Decimal("0"), "count": 0},
        )
        g["income"] += s_k
    for advance, gap in shortfall_rows:
        g = totals.setdefault(
            advance.base_currency,
            {"income": Decimal("0"), "expense": Decimal("0"), "count": 0},
        )
        g["expense"] += gap

    if display_currency:
        display_currency = display_currency.upper()
        income = expense = Decimal("0")
        count = 0
        for cur, g in totals.items():
            if cur == display_currency:
                rate = Decimal("1")
            else:
                fetched = get_rate(cur, display_currency)
                if fetched is None:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail=(
                            f"Cannot fetch exchange rate {cur}→{display_currency}. "
                            "Pick another display_currency or use grouped mode."
                        ),
                    )
                rate = Decimal(str(fetched))
            income += g["income"] * rate
            expense += g["expense"] * rate
            count += g["count"]
        return TransactionSummaryByCurrency(
            groups=[
                TransactionSummary(
                    base_currency=display_currency,
                    total_income=income,
                    total_expense=expense,
                    net=income - expense,
                    transaction_count=count,
                )
            ]
        )

    return TransactionSummaryByCurrency(
        groups=[
            TransactionSummary(
                base_currency=cur,
                total_income=g["income"],
                total_expense=g["expense"],
                net=g["income"] - g["expense"],
                transaction_count=g["count"],
            )
            for cur, g in sorted(totals.items())
        ]
    )


@router.get("/reports/balance")
def get_balance(
    ledger_id: Optional[int] = None,
    currency: Optional[str] = Query(
        None, min_length=3, max_length=3, description="只看该货币的账户；缺省 = 返回全部"
    ),
    display_currency: Optional[str] = Query(
        None,
        min_length=3,
        max_length=3,
        description="把各账户余额按 frankfurter 最新汇率折算成该货币显示（仅展示，不改记账）",
    ),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Per-account current balance (opening balance + transaction flows) in each
    account's own default_currency, scoped to the given user's accounts.
    Optionally filtered by ledger_id or account currency (case-insensitive).
    With display_currency every balance is converted into that currency via
    live rates (balance/balance_currency reflect the conversion; the account's
    native currency stays in default_currency).

    Note: opening balance and transaction flows are both denominated in the
    account's currency (flows convert per txn). Cross-currency totals should
    aggregate via base_amount, not by summing these values.
    """
    q = db.query(Account).filter(Account.user_id == user.id)
    if currency:
        q = q.filter(Account.default_currency == currency.upper())
    accounts = q.all()
    result = []

    target = display_currency.upper() if display_currency else None
    for account in accounts:
        balance = current_balance(db, account, ledger_id)
        bal_currency = account.default_currency

        if target and bal_currency.upper() != target:
            fetched = get_rate(bal_currency, target)
            if fetched is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=(
                        f"Cannot fetch exchange rate {bal_currency}→{target}. "
                        "Pick another display_currency or use native balances."
                    ),
                )
            balance = balance * Decimal(str(fetched))
            bal_currency = target
        elif target:
            bal_currency = target

        result.append(
            {
                "account_id": account.id,
                "account_name": account.name,
                "account_type": account.type,
                "default_currency": account.default_currency,
                "balance": float(balance),
                "balance_currency": bal_currency,
                "off_book": bool(account.off_book),
            }
        )

    return result


@router.get("/reports/monthly")
def get_monthly(
    year: int = Query(..., ge=2000, le=2100),
    ledger_id: Optional[int] = None,
    include_off_book: bool = Query(False, description="统计表外账户（公司卡/代付等）的交易"),
    display_currency: Optional[str] = Query(
        None,
        min_length=3,
        max_length=3,
        description="折算到该货币显示（按 frankfurter 最新汇率）；缺省 = 按账本货币各一条序列",
    ),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Monthly income and expenses for a year: one 12-month series per
    transactions.base_currency (ledger currency). With display_currency all
    series are converted into that currency via live rates (display-time
    conversion) and a single series is returned.
    Off-book payer txns are excluded unless include_off_book."""
    # refunds net against their ORIGINAL's month (restatement) — same split
    # as get_summary: they re-enter below keyed by the original's month
    q = db.query(Transaction).filter(
        Transaction.user_id == user.id,
        Transaction.type != TransactionType.refund,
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

    # totals[(month, currency)] → per-type sums in that ledger currency
    totals: dict[tuple[int, str], dict[str, Decimal]] = {}
    for tx in q.all():
        g = totals.setdefault(
            (tx.txn_date.month, tx.base_currency),
            {"income": Decimal("0"), "expense": Decimal("0")},
        )
        if tx.type == TransactionType.income:
            g["income"] += tx.base_amount
        elif tx.type == TransactionType.expense:
            g["expense"] += tx.base_amount

    for tx in refunds_by_original_window(
        db,
        date(year, 1, 1),
        date(year + 1, 1, 1),
        None if include_off_book else False,
        user_id=user.id,
        ledger_id=ledger_id,
    ):
        g = totals.setdefault(
            (tx.refunded_txn.txn_date.month, tx.base_currency),
            {"income": Decimal("0"), "expense": Decimal("0")},
        )
        g["expense"] -= tx.base_amount

    # proxy settlement: surplus lands the crossing repayment leg's month,
    # shortfall lands the advance's month (restatement — a March advance
    # written off in June raises March, not June)
    surplus_rows, shortfall_rows = proxy_settlement_window(
        db,
        date(year, 1, 1),
        date(year + 1, 1, 1),
        None if include_off_book else False,
        user_id=user.id,
        ledger_id=ledger_id,
    )
    for leg, s_k in surplus_rows:
        g = totals.setdefault(
            (leg.txn_date.month, leg.base_currency),
            {"income": Decimal("0"), "expense": Decimal("0")},
        )
        g["income"] += s_k
    for advance, gap in shortfall_rows:
        g = totals.setdefault(
            (advance.txn_date.month, advance.base_currency),
            {"income": Decimal("0"), "expense": Decimal("0")},
        )
        g["expense"] += gap

    def _rates(target: str) -> dict[str, Decimal]:
        """One live rate per source currency → target (1 for same)."""
        rates: dict[str, Decimal] = {}
        for src in {c for (_, c) in totals}:
            if src == target:
                rates[src] = Decimal("1")
                continue
            fetched = get_rate(src, target)
            if fetched is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=(
                        f"Cannot fetch exchange rate {src}→{target}. "
                        "Pick another display_currency or use grouped mode."
                    ),
                )
            rates[src] = Decimal(str(fetched))
        return rates

    def _months(cur: str, rates: dict[str, Decimal] | None) -> list[dict]:
        """One series' 12 months. Grouped mode (rates=None): only cells booked
        in ``cur``. Converted mode: every cell scaled by rates[src]."""
        months = []
        for m in range(1, 13):
            income = expense = Decimal("0")
            for (mm, src), g in totals.items():
                if mm != m:
                    continue
                if rates is None:
                    if src != cur:
                        continue
                    rate = Decimal("1")
                else:
                    rate = rates[src]
                income += g["income"] * rate
                expense += g["expense"] * rate
            months.append(
                {
                    "month": m,
                    "income": float(income),
                    "expense": float(expense),
                    "net": float(income - expense),
                }
            )
        return months

    if display_currency:
        target = display_currency.upper()
        return {
            "year": year,
            "series": [{"currency": target, "months": _months(target, _rates(target))}],
        }

    return {
        "year": year,
        "series": [
            {"currency": cur, "months": _months(cur, None)}
            for cur in sorted({c for (_, c) in totals})
        ],
    }


@router.get("/metrics/jetson")
def jetson_metrics():
    """Real-time Jetson Orin hardware statistics (CPU, GPU, temperature, RAM)."""
    return get_jetson_stats()
