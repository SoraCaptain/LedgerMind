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
from datetime import date, datetime, timedelta
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session, aliased, joinedload

from app.models.account import Account
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType
from app.services.exchange_rate import get_rate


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


# ── AA lump split (AA_REPAY_DESIGN §3.3): one repayment covering many expenses ──

# auto title of the independent income row booked for an over-repayment
# (§3.4 ①) — a real row, keeping the Σrefund ≤ original cap invariant
AA_SURPLUS_TITLE = "AA 多还款"


class RefundAllocation:
    """One refund leg the split plan wants to create.

    amount/currency is the leg's own denomination: full offsets ride the
    ORIGINAL's currency so the same-currency rate inheritance books them at
    the original's rate (rate-independent); the final partial leg rides the
    collection rail (the currency the money arrived in). remaining_base is
    the un-refunded cap this leg allocated against — the plan display's
    per-expense net is remaining_base − amount_base."""

    def __init__(self, original: Transaction, amount: Decimal, currency: str,
                 amount_base: Decimal, remaining_base: Decimal):
        self.original = original
        self.amount = amount
        self.currency = currency
        self.amount_base = amount_base
        self.remaining_base = remaining_base


def plan_refund_split(
    db: Session,
    targets: list[Transaction],
    total_amount: Decimal,
    currency: str | None,
    ledger_cur: str | None,
) -> list[RefundAllocation] | None:
    """Deterministic allocator for a lump AA repayment (no LLM), mirror of
    plan_proxy_settlement: exact match first → FIFO settle. The essential
    difference: NO surplus carrier — an over-repayment is an error state for
    refunds (not a fee), so a total above Σ remainings is never allocated
    here; the caller surfaces the leftover as the §3.4 surplus ask. All
    money arithmetic runs in the ledger base; the collection currency only
    shapes the final partial leg's denomination. Targets must be expenses in
    the caller-resolved ledger; they are walked by (txn_date, id). Returns
    None when no rate can price the total or nothing is allocatable."""
    ledger_cur = (ledger_cur or "").upper()
    cur = (currency or ledger_cur or "").upper()
    total = Decimal(str(total_amount))
    if cur == ledger_cur:
        total_base = total
    else:
        rate = get_rate(cur, ledger_cur) if ledger_cur else None
        if rate is None:
            return None
        total_base = total * Decimal(str(rate))
    if total_base <= 0:
        return None

    remainings = []
    for t in sorted(targets, key=lambda x: (x.txn_date, x.id)):
        _sum_orig, repaid_base, _all_same = refund_legs(db, t)
        remainings.append((t, (t.base_amount or Decimal("0")) - repaid_base))

    # ① exact match: the total settles ONE expense's remaining dead-on —
    # allocate all of it there（「那两笔」说松了但恰好只欠一笔时不误拆）
    for t, rem in remainings:
        if rem > 0 and abs(total_base - rem) < Decimal("0.005"):
            return [_refund_full_allocation(t, rem)]

    # ② FIFO walk; the total may run out mid-way (last leg partial) or
    # outrun every cap (leftover = the caller's surplus, never carried)
    allocations: list[RefundAllocation] = []
    left = total_base
    for t, rem in remainings:
        if left <= 0:
            break
        if rem <= 0:
            continue  # already fully refunded — no leg wants it
        if left >= rem:
            allocations.append(_refund_full_allocation(t, rem))
            left -= rem
        else:
            allocations.append(_refund_partial_allocation(left, cur, ledger_cur, t, rem))
            left = Decimal("0")
            break
    return allocations or None


def _refund_full_allocation(original: Transaction, rem_base: Decimal) -> RefundAllocation:
    """Leg that fully offsets one expense, in the EXPENSE's currency (rate
    inheritance → the pair stays rate-independent)."""
    rate = original.exchange_rate
    rem_orig = (rem_base / Decimal(str(rate))) if rate else rem_base
    return RefundAllocation(original, rem_orig, (original.currency or ""), rem_base, rem_base)


def _refund_partial_allocation(amt_base: Decimal, collect_cur: str, ledger_cur: str,
                               original: Transaction, rem_base: Decimal) -> RefundAllocation:
    """Final partial leg on the collection rail — the one denomination the
    money actually arrived in (mirror of the proxy planner's rail)."""
    if collect_cur == ledger_cur or not ledger_cur:
        amt = amt_base
    else:
        rate = get_rate(ledger_cur, collect_cur)
        amt = (amt_base / Decimal(str(rate))) if rate is not None else amt_base
    return RefundAllocation(original, amt, collect_cur, amt_base, rem_base)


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

# ±days around a day named in the original_ref (AA_REPAY_DESIGN §3.5) — the
# first scoring pass's window; NOT the reconcile knob (a different contract)
REF_DATE_WINDOW_DAYS = 2


def _refund_date_window(ref_date: date) -> tuple[datetime, datetime]:
    """[d−2 00:00, d+3 00:00) over naive-UTC txn_date — both edge days
    inclusive; the ±2-day slack plus the search's zero-hit fallback absorb a
    wall-clock day bleeding a few hours across the UTC day boundary."""
    day = datetime(ref_date.year, ref_date.month, ref_date.day)
    return (
        day - timedelta(days=REF_DATE_WINDOW_DAYS),
        day + timedelta(days=REF_DATE_WINDOW_DAYS + 1),
    )


def _refund_expense_rows(
    db: Session, user_id: int, ledger_id: int, window: tuple[datetime, datetime] | None,
) -> list[Transaction]:
    """The ledger's payer expenses, newest first, capped at 500 — narrowed
    to ``window`` when given."""
    q = db.query(Transaction).filter(
        Transaction.user_id == user_id,
        Transaction.ledger_id == ledger_id,
        Transaction.type == TransactionType.expense,
    )
    if window is not None:
        q = q.filter(Transaction.txn_date >= window[0], Transaction.txn_date < window[1])
    return q.order_by(Transaction.txn_date.desc(), Transaction.id.desc()).limit(500).all()


def _score_refund_rows(
    rows: list[Transaction], ref: str, refund_amt: float,
    refund_currency: str | None, refund_base: float | None,
) -> list[tuple[float, int, Transaction]]:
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
        # amount signal only in comparable denominations: same currency →
        # original_amount vs the refund's own amount; else the refund
        # converted to the ledger base vs base_amount — BOTH sides of the
        # gap must be in the same denomination
        cmp_amt = cmp_refund = None
        if refund_currency and (t.currency or "").upper() == refund_currency.upper():
            cmp_amt, cmp_refund = float(t.original_amount), refund_amt
        elif refund_base is not None:
            cmp_amt, cmp_refund = float(t.base_amount), refund_base
        if cmp_amt and cmp_refund:
            gap = abs(cmp_amt - cmp_refund) / cmp_amt
            score += 1.5 if gap == 0 else (0.75 if gap <= 0.1 else 0.0)
        elif not ref:
            continue  # no reference text and no usable amount signal — noise
        if score > 0:
            scored.append((score, t.id, t))
    scored.sort(key=lambda s: (-s[0], -s[1]))
    return scored


def search_refund_candidates(
    db: Session,
    user_id: int,
    ledger_id: int,
    original_ref: str,
    refund_amount: Decimal,
    refund_currency: str | None = None,
    limit: int = 3,
    *,
    ref_date: date | None = None,
) -> list[Transaction]:
    """Deterministic original-expense candidates for an agent refund — no
    LLM. Payer expenses in the ledger scored by merchant fuzzy / title
    substring / amount closeness, recency as tiebreaker. Amount closeness
    compares in the refund's OWN currency against original_amount when the
    candidate shares it (a 340.97 HKD refund must find a 351.99 HKD original
    whose base is 1400 TWD — raw base vs amount would miss it); any other
    stated currency converts to the ledger base at the live rate (≈) and
    compares base_amount — cross-currency originals must stay visible (a
    278.54 HKD refund against a 1140.96 TWD original scored 0 before; rate
    unavailable → no amount signal, never a wrong one). With no stated
    currency the refund is ledger-denominated and base amounts compare
    directly. No hard amount pre-filter — cross-currency bases make it
    wrong, and the write path enforces the real cap anyway. Zero-hit
    callers fall back to the HITL ask (a #id answer bypasses this search
    entirely).

    ``ref_date`` (AA_REPAY_DESIGN §3.5): a day parsed from the ref narrows
    the FIRST pass to ±REF_DATE_WINDOW_DAYS before scoring — the scoring
    itself is unchanged (a date alone never picks an expense) and the dated
    pass reaches past the recency cap (a「2024年8月15号」original is findable
    under 500 newer rows). Zero SCORED hits there — a window with rows but
    no amount/text signal counts the same as an empty one — falls back to
    the undated search below; never a silent dead end."""
    ref = (original_ref or "").strip().lower()
    refund_amt = float(refund_amount)
    ledger = db.get(Ledger, ledger_id)
    ledger_cur = ((ledger.currency if ledger else None) or "").upper()
    refund_base = refund_amt   # unstated currency = ledger-denominated
    if refund_currency and refund_currency.upper() != ledger_cur:
        # a foreign-stated refund needs the ledger base for comparison; an
        # unknown ledger currency leaves no comparable denomination
        rate = get_rate(refund_currency, ledger_cur) if ledger_cur else None
        refund_base = refund_amt * rate if rate is not None else None

    def _score(window: tuple[datetime, datetime] | None) -> list[tuple[float, int, Transaction]]:
        return _score_refund_rows(
            _refund_expense_rows(db, user_id, ledger_id, window),
            ref, refund_amt, refund_currency, refund_base,
        )

    scored = _score(_refund_date_window(ref_date)) if ref_date is not None else []
    if not scored:
        scored = _score(None)
    return [t for _, _, t in scored[:limit]]
