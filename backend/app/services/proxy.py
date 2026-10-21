"""Proxy-purchase (代购) transaction validation + settlement queries, shared
by the REST router and the report call sites (design: PROXY_DESIGN.md).

A proxy_in repayment settles against its proxy_out advance
(``proxy_txn_id``): neither leg's gross ever touches income/expense stats —
only the SURPLUS (Σ repayments above the advance, per crossing leg) counts
as income, and only a CLOSED advance's SHORTFALL (advance − Σ repayments)
restates into the advance month's expense.

There is deliberately NO cap check mirror of ``check_refund_cap``:
over-repayment is the feature (the surplus IS the proxy fee). Don't "fix"
this in a future pass.

Surplus/shortfall are stateless derivations of the CURRENT rows — any edit
(new repayment, amount change, close/reopen) just recomputes them.
"""
from datetime import date, datetime
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.category import Category, CategoryType
from app.models.transaction import Transaction, TransactionType

PROXY_INCOME_CATEGORY_NAME = "代购收入"


def resolve_proxy_original(
    db: Session, user_id: int, proxy_txn_id: int, ledger_id: int
) -> Transaction:
    """The linked proxy_out advance a repayment settles against — owned,
    type=proxy_out, same ledger. Mirrors resolve_refund_original."""
    original = db.get(Transaction, proxy_txn_id)
    if not original or original.user_id != user_id:
        raise HTTPException(status_code=404, detail="Original transaction not found")
    if original.type != TransactionType.proxy_out:
        raise HTTPException(
            status_code=422, detail=f"代购回款只能挂代购垫付交易（该笔 type={original.type}）"
        )
    if original.ledger_id != ledger_id:
        raise HTTPException(status_code=422, detail="代购回款必须与垫付同账本")
    return original


def proxy_legs(db: Session, original_id: int) -> list[Transaction]:
    """Repayment legs already linked to an advance (delete guard + surplus
    math feed)."""
    return (
        db.query(Transaction)
        .filter(Transaction.proxy_txn_id == original_id)
        .order_by(Transaction.txn_date, Transaction.id)
        .all()
    )


def ensure_proxy_income_category(db: Session, user_id: int) -> Category:
    """Lazily create the per-user fixed category the derived surplus is
    presented under (PROXY_DESIGN §5.5). Called on the first proxy txn of a
    user; (user_id, name) unique keeps repeats a no-op lookup. The surplus
    itself stays a derivation — no synthetic transaction row is ever created
    pointing here."""
    row = (
        db.query(Category)
        .filter(Category.user_id == user_id, Category.name == PROXY_INCOME_CATEGORY_NAME)
        .first()
    )
    if row is None:
        row = Category(
            user_id=user_id, name=PROXY_INCOME_CATEGORY_NAME, type=CategoryType.income
        )
        db.add(row)
        db.flush()
    return row


def proxy_settlement_window(
    db: Session,
    start: datetime | date | None,
    end: datetime | date | None,
    off_book: bool | None = False,
    *,
    user_id: int | None = None,
    ledger_id: int | None = None,
) -> tuple[list[tuple[Transaction, Decimal]], list[tuple[Transaction, Decimal]]]:
    """(surplus_rows, shortfall_rows) for the report call sites.

    surplus_rows: ``(repayment leg, incremental surplus s_k)`` selected by the
    CROSSING leg's date window and receiving account — the anchor is the leg
    that produces the income (PROXY_DESIGN §5.4). The increment needs the
    pair's full repayment history (legs before the window count toward the
    cumulative), so pairs are re-loaded whole and legs outside the window are
    skipped only at emission. s_k telescopes: Σ s_k = max(0, Σ in − out).

    shortfall_rows: ``(closed advance, shortfall)`` selected by the ADVANCE's
    date window and paying account — the exact mirror of
    refunds_by_original_window (restatement: a March advance written off in
    June raises March's expense). Only proxy_closed advances yield rows.
    ``off_book``: None = no filter, True = only off-book, False = exclude.
    """
    if user_id is None and ledger_id is None:
        raise ValueError("proxy_settlement_window: pass user_id and/or ledger_id")
    scope = []
    if user_id is not None:
        scope.append(Transaction.user_id == user_id)
    if ledger_id is not None:
        scope.append(Transaction.ledger_id == ledger_id)

    # ── surplus: window on the crossing (repayment) leg ──
    q = (
        db.query(Transaction)
        .filter(*scope, Transaction.type == TransactionType.proxy_in)
    )
    if start is not None:
        q = q.filter(Transaction.txn_date >= start)
    if end is not None:
        q = q.filter(Transaction.txn_date < end)
    if off_book is not None:
        q = q.join(Account, Transaction.account_id == Account.id).filter(
            Account.off_book.is_(off_book)
        )
    in_window = q.all()

    surplus: list[tuple[Transaction, Decimal]] = []
    legs_by_out: dict[int, list[Transaction]] = {}
    for leg in in_window:
        legs_by_out.setdefault(leg.proxy_txn_id, []).append(leg)
    for out_id, _ in legs_by_out.items():
        advance = db.get(Transaction, out_id)
        if advance is None:  # dangling FK — nothing to settle against
            continue
        window_ids = {leg.id for leg in legs_by_out[out_id]}
        cum = Decimal("0")
        prev_pos = Decimal("0")
        for leg in proxy_legs(db, out_id):  # (txn_date, id) order
            cum += leg.base_amount or Decimal("0")
            pos = max(Decimal("0"), cum - (advance.base_amount or Decimal("0")))
            s_k = pos - prev_pos
            if s_k > 0 and leg.id in window_ids:
                surplus.append((leg, s_k))
            prev_pos = pos

    # ── shortfall: window on the advance leg (restatement) ──
    q2 = (
        db.query(Transaction)
        .filter(
            *scope,
            Transaction.type == TransactionType.proxy_out,
            Transaction.proxy_closed.is_(True),
        )
    )
    if start is not None:
        q2 = q2.filter(Transaction.txn_date >= start)
    if end is not None:
        q2 = q2.filter(Transaction.txn_date < end)
    if off_book is not None:
        q2 = q2.join(Account, Transaction.account_id == Account.id).filter(
            Account.off_book.is_(off_book)
        )
    shortfall: list[tuple[Transaction, Decimal]] = []
    for advance in q2.all():
        repaid = (
            db.query(func.sum(Transaction.base_amount))
            .filter(Transaction.proxy_txn_id == advance.id)
            .scalar()
            or Decimal("0")
        )
        gap = (advance.base_amount or Decimal("0")) - repaid
        if gap > 0:
            shortfall.append((advance, gap))

    return surplus, shortfall
