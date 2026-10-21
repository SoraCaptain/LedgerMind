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

import difflib
from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.category import Category, CategoryType
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType
from app.services.exchange_rate import get_rate

PROXY_INCOME_CATEGORY_NAME = "代购收入"

# merchant-name similarity floor for candidate scoring (typo tolerance) —
# the refunds module keeps the canonical copy; same value here
MERCHANT_FUZZY_THRESHOLD = 0.6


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


def proxy_repayment_totals(
    db: Session, advance: Transaction, exclude_id: int | None = None
) -> tuple[Decimal, Decimal, bool]:
    """(Σ advance-currency amounts over same-currency legs, Σ base_amount
    over ALL legs, every-leg-shares-the-advance's-currency).

    Mirror of refund_legs: the same-currency sum is the rate-independent
    truth for previews (surplus in the original currency, immune to drift);
    any cross-currency leg falls back to ledger-base arithmetic (≈)."""
    rows = db.query(Transaction.original_amount, Transaction.base_amount, Transaction.currency).filter(
        Transaction.proxy_txn_id == advance.id
    )
    if exclude_id is not None:
        rows = rows.filter(Transaction.id != exclude_id)
    sum_orig = Decimal("0")
    sum_base = Decimal("0")
    all_same = True
    for amt, base, cur in rows.all():
        sum_base += base or Decimal("0")
        if (cur or "").upper() == (advance.currency or "").upper():
            sum_orig += amt or Decimal("0")
        else:
            all_same = False
    return sum_orig, sum_base, all_same


def search_proxy_candidates(
    db: Session,
    user_id: int,
    ledger_id: int,
    proxy_ref: str,
    collect_amount: Decimal,
    collect_currency: str | None = None,
    limit: int = 3,
) -> list[Transaction]:
    """Deterministic proxy_out advance candidates for an agent repayment —
    no LLM. Shape mirrors search_refund_candidates exactly (merchant fuzzy /
    title substring / amount closeness / recency tiebreaker); the amount
    signal DIRECTION is inverted (a repayment hunts the advance it settles)
    but the comparison denominations are the same: same currency → the
    advance's original_amount vs the repayment's own amount; else the
    repayment converted to the ledger base vs base_amount. A live-rate miss
    yields no amount signal, never a wrong one. No cap filtering here —
    over-repayment is legal (the surplus is the fee), so a fully repaid
    advance stays visible; the user arbitrates in the pick round."""
    ref = (proxy_ref or "").strip().lower()
    collect_amt = float(collect_amount)
    ledger = db.get(Ledger, ledger_id)
    ledger_cur = ((ledger.currency if ledger else None) or "").upper()
    collect_base = collect_amt   # unstated currency = ledger-denominated
    if collect_currency and ledger_cur and collect_currency.upper() != ledger_cur:
        rate = get_rate(collect_currency, ledger_cur)
        collect_base = collect_amt * rate if rate is not None else None
    rows = (
        db.query(Transaction)
        .filter(
            Transaction.user_id == user_id,
            Transaction.ledger_id == ledger_id,
            Transaction.type == TransactionType.proxy_out,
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
        cmp_amt = cmp_collect = None
        if collect_currency and (t.currency or "").upper() == collect_currency.upper():
            cmp_amt, cmp_collect = float(t.original_amount), collect_amt
        elif collect_base is not None:
            cmp_amt, cmp_collect = float(t.base_amount), collect_base
        if cmp_amt and cmp_collect:
            gap = abs(cmp_amt - cmp_collect) / cmp_amt
            score += 1.5 if gap == 0 else (0.75 if gap <= 0.1 else 0.0)
        elif not ref:
            continue  # no reference text and no usable amount signal — noise
        if score > 0:
            scored.append((score, t.id, t))
    scored.sort(key=lambda s: (-s[0], -s[1]))
    return [t for _, _, t in scored[:limit]]


# ── lump settlement (PROXY_DESIGN §8): one repayment covering many advances ──


class ProxyAllocation:
    """One proxy_in leg the settlement plan wants to create.

    amount/currency is the leg's own denomination: full settlements are
    expressed in the ADVANCE's currency so the same-currency rate
    inheritance books them at the advance's rate (surplus rate-independent);
    the final partial/surplus-carrying leg rides the collection rail
    (the currency the money arrived in)."""

    def __init__(self, advance: Transaction, amount: Decimal, currency: str,
                 amount_base: Decimal, surplus: Decimal):
        self.advance = advance
        self.amount = amount
        self.currency = currency
        self.amount_base = amount_base
        self.surplus = surplus  # base surplus THIS leg carries (0 except the carrier)


def unsettled_advances(db: Session, user_id: int, ledger_id: int) -> list[Transaction]:
    """Advances whose Σ repayments (base) still fall short of the advance,
    oldest first — the FIFO walk order (also the lump-settlement trigger's
    "is there anything multi to settle" probe). Fully repaid advances are
    settled; no further leg wants them (over-repaying one while others wait
    would misattribute the surplus)."""
    advances = (
        db.query(Transaction)
        .filter(
            Transaction.user_id == user_id,
            Transaction.ledger_id == ledger_id,
            Transaction.type == TransactionType.proxy_out,
        )
        .order_by(Transaction.txn_date, Transaction.id)
        .all()
    )
    out = []
    for adv in advances:
        _orig, repaid_base, _same = proxy_repayment_totals(db, adv)
        if (adv.base_amount or Decimal("0")) > repaid_base:
            out.append(adv)
    return out


def plan_proxy_settlement(
    db: Session,
    user_id: int,
    ledger_id: int,
    total_amount: Decimal,
    currency: str | None,
) -> list[ProxyAllocation] | None:
    """Deterministic allocator for a lump repayment (no LLM):
    exact match first → FIFO settle → the leftover is the surplus, hung on
    the LAST allocated advance (its leg = remaining + surplus). All money
    arithmetic runs in the ledger base; the collection currency only shapes
    the final leg's denomination. Returns None when nothing is unsettled.

    Greedy invariant: no advance except the surplus carrier is over-repaid,
    so Σ per-pair surpluses equals the true total surplus
    max(0, total − Σ covered remainings) (PROXY_DESIGN §8.3)."""
    ledger = db.get(Ledger, ledger_id)
    ledger_cur = ((ledger.currency if ledger else None) or "").upper()
    cur = (currency or ledger_cur or "").upper()
    total = Decimal(str(total_amount))
    # total in ledger base: the same rail for every remaining comparison
    if cur == ledger_cur:
        total_base = total
    else:
        rate = get_rate(cur, ledger_cur)
        if rate is None:
            return None
        total_base = total * Decimal(str(rate))

    advances = unsettled_advances(db, user_id, ledger_id)
    if not advances:
        return None

    def _remaining_base(adv: Transaction) -> Decimal:
        _o, repaid, _s = proxy_repayment_totals(db, adv)
        return (adv.base_amount or Decimal("0")) - repaid

    remainings = [(adv, _remaining_base(adv)) for adv in advances]

    # ① exact match: the total settles ONE advance dead-on — allocate all of
    # it there and stop (「几笔一起」said loosely about a single 250 that
    # exactly clears the 球鞋 advance must not FIFO-drizzle into others)
    for adv, rem in remainings:
        if abs(total_base - rem) < Decimal("0.005"):
            return [_full_allocation(adv, rem)]

    # ② FIFO walk; the last leg absorbs whatever is left (partial repayment,
    # or remaining + surplus when the total outruns every advance)
    allocations: list[ProxyAllocation] = []
    left = total_base
    for adv, rem in remainings:
        if left <= 0:
            break
        if left >= rem:
            allocations.append(_full_allocation(adv, rem))
            left -= rem
        else:
            allocations.append(_partial_allocation(left, cur, ledger_cur, adv))
            left = Decimal("0")
            break
    if not allocations:
        return None
    if left > 0:
        # surplus carrier = the LAST allocated advance (design: 金额最大/最后
        # 一笔 — FIFO order makes it the newest settled). The walk only ends
        # with left > 0 when EVERY advance was fully settled, so the carrier
        # is always a full allocation in its own currency; the surplus joins
        # it at the advance's stored rate — one leg, one denomination
        carrier = allocations[-1]
        rate = carrier.advance.exchange_rate
        carrier.amount += left / rate if rate else left
        carrier.amount_base += left
        carrier.surplus = left
    return allocations


def _full_allocation(adv: Transaction, rem_base: Decimal) -> ProxyAllocation:
    """Leg that fully settles one advance, in the ADVANCE's currency (rate
    inheritance → the pair stays rate-independent)."""
    rate = adv.exchange_rate
    rem_orig = (rem_base / rate) if rate else rem_base
    return ProxyAllocation(adv, rem_orig, (adv.currency or ""), rem_base, Decimal("0"))


def _partial_allocation(amt_base: Decimal, collect_cur: str, ledger_cur: str,
                        adv: Transaction) -> ProxyAllocation:
    """Final partial leg on the collection rail — the one denomination the
    money actually arrived in."""
    if collect_cur == ledger_cur or not ledger_cur:
        amt = amt_base
    else:
        rate = get_rate(ledger_cur, collect_cur)
        amt = (amt_base / Decimal(str(rate))) if rate is not None else amt_base
    return ProxyAllocation(adv, amt, collect_cur, amt_base, Decimal("0"))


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
