"""Refund transaction validation + restatement queries + agent candidate
search, shared by the REST router, the report call sites, and the agent
record path.

A refund nets against its original expense (``refunded_txn_id``): income
stats never see it, expense stats subtract it — the net equals fee plus the
unrefunded part. Write-side invariants live here; the restatement query
selects refunds by their ORIGINAL's date window/payer (a March expense
refunded in April lowers March's totals, not April's). The agent record
path catches HTTPException and surfaces ``detail`` as the chat reply.
"""
import difflib
from datetime import date, datetime
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session, aliased, joinedload

from app.models.account import Account
from app.models.transaction import Transaction, TransactionType


def resolve_refund_original(
    db: Session, user_id: int, refunded_txn_id: int, ledger_id: int
) -> Transaction:
    """The linked expense a refund nets against — owned, type=expense, same
    ledger. A foreign id 404s (never resolves), mirroring the _owned_* lookups."""
    original = db.get(Transaction, refunded_txn_id)
    if not original or original.user_id != user_id:
        raise HTTPException(status_code=404, detail="Original transaction not found")
    if original.type != TransactionType.expense:
        raise HTTPException(
            status_code=422, detail=f"退款只能挂支出交易（该笔 type={original.type}）"
        )
    if original.ledger_id != ledger_id:
        raise HTTPException(status_code=422, detail="退款必须与原支出同账本")
    return original


def refunded_base_total(db: Session, original_id: int, exclude_id: int | None = None) -> Decimal:
    """Σ base_amount of refunds already linked to an original expense."""
    q = db.query(func.sum(Transaction.base_amount)).filter(
        Transaction.refunded_txn_id == original_id
    )
    if exclude_id is not None:
        q = q.filter(Transaction.id != exclude_id)
    return q.scalar() or Decimal("0")


def refund_legs(
    db: Session, original: Transaction, exclude_id: int | None = None
) -> tuple[Decimal, Decimal, bool]:
    """(Σ original-currency amounts over same-currency legs, Σ base_amount
    over ALL legs, every-leg-shares-the-original's-currency).

    Same-currency sums are the rate-independent truth: fully refunding a
    351.99 HKD expense is never an over-refund no matter how HKD→ledger
    rates moved between the expense and the refund. Any cross-currency leg
    falls back to ledger-base arithmetic (approximation)."""
    rows = db.query(Transaction.original_amount, Transaction.base_amount, Transaction.currency).filter(
        Transaction.refunded_txn_id == original.id
    )
    if exclude_id is not None:
        rows = rows.filter(Transaction.id != exclude_id)
    sum_orig = Decimal("0")
    sum_base = Decimal("0")
    all_same = True
    for amt, base, cur in rows.all():
        sum_base += base or Decimal("0")
        if (cur or "").upper() == (original.currency or "").upper():
            sum_orig += amt or Decimal("0")
        else:
            all_same = False
    return sum_orig, sum_base, all_same


def check_refund_cap(
    db: Session,
    original: Transaction,
    new_original_amount: Decimal,
    new_currency: str | None,
    new_base_amount: Decimal,
    exclude_id: int | None = None,
) -> None:
    """Σ refunds ≤ original. Same-currency legs compare in the ORIGINAL's
    currency (rate-independent); any cross-currency leg falls back to the
    ledger base (approximation). Partial refunds may span multiple rows;
    over-refunding is a client error."""
    sum_orig, sum_base, all_same = refund_legs(db, original, exclude_id)
    if all_same and (new_currency or "").upper() == (original.currency or "").upper():
        cap, total, add, dim = original.original_amount, sum_orig, new_original_amount, "原币"
    else:
        cap, total, add, dim = original.base_amount, sum_base, new_base_amount, "账本币"
    if total + add > cap:
        raise HTTPException(
            status_code=422,
            detail=f"超退：原支出 {cap}，已退 {total}，本笔 {add}（均按{dim}）",
        )


def refunds_by_original_window(
    db: Session,
    start: datetime | date | None,
    end: datetime | date | None,
    payer_off_book: bool | None = False,
    *,
    user_id: int | None = None,
    ledger_id: int | None = None,
) -> list[Transaction]:
    """Refunds selected by the ORIGINAL's date window and payer (restatement)
    — the caller subtracts their base_amount from expense totals.
    ``payer_off_book``: None = no filter, True = only off-book payers,
    False = exclude them (mirrors the report call sites' Account join on the
    expense side). Scope: user_id and/or ledger_id — at least one."""
    if user_id is None and ledger_id is None:
        raise ValueError("refunds_by_original_window: pass user_id and/or ledger_id")
    orig = aliased(Transaction)
    scope = []
    if user_id is not None:
        scope.append(Transaction.user_id == user_id)
    if ledger_id is not None:
        scope.append(Transaction.ledger_id == ledger_id)
    q = (
        db.query(Transaction)
        .join(orig, Transaction.refunded_txn_id == orig.id)
        .options(joinedload(Transaction.refunded_txn))
        .filter(
            *scope,
            Transaction.type == TransactionType.refund,
        )
    )
    if start is not None:
        q = q.filter(orig.txn_date >= start)
    if end is not None:
        q = q.filter(orig.txn_date < end)
    if payer_off_book is not None:
        q = q.join(Account, orig.account_id == Account.id).filter(
            Account.off_book.is_(payer_off_book)
        )
    return q.all()


# merchant-name similarity floor for candidate scoring (typo tolerance)
MERCHANT_FUZZY_THRESHOLD = 0.6


def search_refund_candidates(
    db: Session,
    user_id: int,
    ledger_id: int,
    original_ref: str,
    refund_amount: Decimal,
    refund_currency: str | None = None,
    limit: int = 3,
) -> list[Transaction]:
    """Deterministic original-expense candidates for an agent refund — no
    LLM. Payer expenses in the ledger scored by merchant fuzzy / title
    substring / amount closeness, recency as tiebreaker. Amount closeness
    compares in the refund's OWN currency against original_amount when the
    candidate shares it (a 340.97 HKD refund must find a 351.99 HKD original
    whose base is 1400 TWD — raw base vs amount would miss it); with no
    stated currency both sides default to the ledger currency and base
    amounts compare directly. No hard amount pre-filter — cross-currency
    bases make it wrong, and the write path enforces the real cap anyway.
    Zero-hit callers fall back to the HITL ask (a #id answer bypasses this
    search entirely)."""
    ref = (original_ref or "").strip().lower()
    refund_amt = float(refund_amount)
    rows = (
        db.query(Transaction)
        .filter(
            Transaction.user_id == user_id,
            Transaction.ledger_id == ledger_id,
            Transaction.type == TransactionType.expense,
        )
        .order_by(Transaction.txn_date.desc(), Transaction.id.desc())
        .limit(500)
        .all()
    )
    scored: list[tuple[float, int, Transaction]] = []
    for t in rows:
        merchant = (t.merchant or "").strip().lower()
        title = (t.title or "").strip().lower()
        score = 0.0
        if ref:
            if merchant and (ref in merchant or merchant in ref):
                score += 4.0
            elif merchant and len(ref) >= 2:
                ratio = difflib.SequenceMatcher(None, ref, merchant).ratio()
                if ratio >= MERCHANT_FUZZY_THRESHOLD:
                    score += 3.0 * ratio
            if title and (ref in title or title in ref):
                score += 3.0
        # amount signal only in comparable denominations
        cmp_amt = None
        if refund_currency and (t.currency or "").upper() == refund_currency.upper():
            cmp_amt = float(t.original_amount)
        elif not refund_currency:
            cmp_amt = float(t.base_amount)  # both sides ledger-denominated
        if cmp_amt and refund_amt:
            gap = abs(cmp_amt - refund_amt) / cmp_amt
            score += 1.5 if gap == 0 else (0.75 if gap <= 0.1 else 0.0)
        elif not ref:
            continue  # no reference text and no usable amount signal — noise
        if score > 0:
            scored.append((score, t.id, t))
    scored.sort(key=lambda s: (-s[0], -s[1]))
    return [t for _, _, t in scored[:limit]]
