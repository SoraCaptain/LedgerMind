"""Habit-derived suggestions from a user's own transaction history.

Three endpoints share one aggregation layer over recurring expense patterns
(same title + category + account) of the active ledger:

- quick-entry chips for the chat empty state (build_suggestions)
- input-assist entities: trigger word → missing-dimension completions
  (build_entities), e.g. typing "八达通" surfaces a "交通" category chip
- time-of-day hints: patterns historically due around now (build_time_hints)

Everything is deterministic SQL/Python aggregation — no LLM calls. Python-side
aggregation on top of a capped recent-txns fetch keeps it dialect-agnostic
(PG/SQLite).

Amounts follow a time-slot-aware, real-number policy (_group_amount): among
the pattern's txns matching NOW (same weekday, then workday/weekend bucket,
then any), prefer an exact amount covering >= 60% of the slice ("the price"),
else the slice's most recent amount. Medians are deliberately not used — an
averaged number corresponds to no real purchase, so users always had to edit
it anyway.
"""

import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import NamedTuple

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.agent.config import settings as agent_settings
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction, TransactionType
from app.models.user import User

# minimum recurrences for a pattern to qualify as a "habit"
MIN_GROUP_COUNT = 2
MAX_SUGGESTIONS = 4
MAX_ENTITIES = 30
# cap on rows fetched for aggregation — ~11 txns/day for 90 days
MAX_ROWS = 1000

# time-hint thresholds: monthly items need fewer recurrences than weekly ones
HINT_MONTHLY_MIN = 2
HINT_WEEKLY_MIN = 2
HINT_DAILY_MIN = 10
HINT_HOUR_WINDOW = 2.0  # hours around the pattern's median hour
MAX_HINTS = 2

# amount policy: an exact amount must cover this share of a time slice to
# count as "the price"; otherwise the slice's most recent amount is shown
AMOUNT_MODE_SHARE = 0.6
# a time slice needs this many txns to beat the coarser fallback level
SLICE_MIN_COUNT = 2

_groups_cache: dict[int, tuple[float, list["_Group"]]] = {}


class _Group(NamedTuple):
    """One recurring (title, category, account) pattern — plain data only,
    safe to cache across requests."""

    subject: str  # display subject: title or category name
    category_id: int | None
    category_name: str | None
    account_id: int | None
    account_name: str | None
    currency: str  # majority currency of the group
    amounts: list[Decimal]  # original_amounts in `currency` only, newest first
    dates: list[datetime]  # txn_date (naive UTC) of the SAME rows as `amounts`


def _fmt_amount(amount: Decimal) -> str:
    """'30.0000' → '30'; '12.50' → '12.5' — keep chip labels short."""
    return format(amount.normalize(), "f")


def _hour_dist(a: float, b: float) -> float:
    """Circular distance between hour-of-day values (23 vs 1 → 2)."""
    d = abs(a - b)
    return min(d, 24.0 - d)


def _mode_or_recent(amounts: list[Decimal]) -> Decimal:
    """Dominant exact amount when it qualifies as "the price", else the newest
    (amounts arrive newest-first from _fetch_groups)."""
    amount, count = Counter(amounts).most_common(1)[0]
    if count >= SLICE_MIN_COUNT and count / len(amounts) >= AMOUNT_MODE_SHARE:
        return amount
    return amounts[0]


def _group_amount(g: _Group, now_local: datetime, tz_offset: int) -> Decimal:
    """Time-slot-aware amount: a Friday-evening dinner must not be priced by
    weekday lunches. Coarser slices are used when a finer one is too thin."""
    now_h = now_local.hour + now_local.minute / 60

    def _slice(same_weekday: bool) -> list[Decimal]:
        out = []
        for amount, date in zip(g.amounts, g.dates):
            local = date - timedelta(minutes=tz_offset)
            weekday_match = (
                local.weekday() == now_local.weekday()
                if same_weekday
                else (local.weekday() >= 5) == (now_local.weekday() >= 5)
            )
            if weekday_match and _hour_dist(local.hour + local.minute / 60, now_h) <= HINT_HOUR_WINDOW:
                out.append(amount)
        return out

    for amounts in (_slice(True), _slice(False), list(g.amounts)):
        if len(amounts) >= SLICE_MIN_COUNT:
            return _mode_or_recent(amounts)
    return g.amounts[0]  # majority-currency filter can shrink a 2-txn group to 1


def _fetch_groups(db: Session, user: User, now_utc: datetime | None = None) -> list[_Group]:
    """Recurring expense patterns of the user's active ledger, newest first."""
    if user.last_ledger_id is None:
        return []

    # the injected clock is authoritative end-to-end — a caller-pinned now
    # must also pin the lookback window, or fixtures drift out with real time
    lookback = (now_utc or datetime.utcnow()) - timedelta(days=agent_settings.habit_lookback_days)
    txns = (
        db.query(Transaction)
        .filter(
            Transaction.user_id == user.id,
            Transaction.ledger_id == user.last_ledger_id,
            Transaction.type == TransactionType.expense,
            Transaction.txn_date >= lookback,
        )
        .order_by(Transaction.txn_date.desc(), Transaction.id.desc())
        .limit(MAX_ROWS)
        .all()
    )
    if not txns:
        return []

    category_ids = {t.category_id for t in txns if t.category_id is not None}
    account_ids = {t.account_id for t in txns if t.account_id is not None}
    category_names = (
        {id_: name for id_, name in db.query(Category.id, Category.name).filter(Category.id.in_(category_ids))}
        if category_ids
        else {}
    )
    accounts = (
        {a.id: a for a in db.query(Account).filter(Account.id.in_(account_ids))}
        if account_ids
        else {}
    )

    raw: dict[tuple, list] = {}
    for t in txns:
        key = ((t.title or "").strip().lower(), t.category_id, t.account_id)
        raw.setdefault(key, []).append(t)

    groups = []
    for rows in raw.values():
        if len(rows) < MIN_GROUP_COUNT:
            continue
        first = rows[0]
        subject = (first.title or "").strip() or category_names.get(first.category_id, "")
        if not subject:
            continue
        # majority currency only — statistics across mixed currencies are
        # meaningless; dates stay zip-aligned with amounts (same rows)
        currency, _ = Counter(t.currency for t in rows).most_common(1)[0]
        kept = [t for t in rows if t.currency == currency]
        groups.append(
            _Group(
                subject=subject,
                category_id=first.category_id,
                category_name=category_names.get(first.category_id),
                account_id=first.account_id,
                account_name=accounts[first.account_id].name if first.account_id in accounts else None,
                currency=currency,
                amounts=[t.original_amount for t in kept],
                dates=[t.txn_date for t in kept],
            )
        )
    return groups


def _get_groups_cached(
    db: Session, user: User, now_utc: datetime | None = None,
) -> list[_Group]:
    now = time.monotonic()
    hit = _groups_cache.get(user.id)
    if hit and now - hit[0] < agent_settings.habit_cache_ttl_sec:
        return hit[1]
    result = _fetch_groups(db, user, now_utc)
    _groups_cache[user.id] = (now, result)
    return result


def _chip(group: _Group, now_local: datetime, tz_offset: int) -> dict:
    """Sendable quick-entry chip for a pattern (label renders, text sends)."""
    amount = _fmt_amount(_group_amount(group, now_local, tz_offset))
    account = group.account_name or ""
    label = f"{group.subject} · {amount} {group.currency}" + (f" · {account}" if account else "")
    text = f"支出 {group.subject} {amount} {group.currency}" + (f" {account}" if account else "")
    return {"label": label, "text": text}


def build_suggestions(
    db: Session, user: User, tz_offset: int = 0, now_utc: datetime | None = None
) -> list[dict]:
    """Recurring-expense quick-entry chips, most frequent habits first."""
    now_local = (now_utc or datetime.utcnow()) - timedelta(minutes=tz_offset)
    groups = _get_groups_cached(db, user, now_utc)
    ranked = sorted(
        groups, key=lambda g: (len(g.amounts), max(g.dates)), reverse=True
    )
    return [_chip(g, now_local, tz_offset) for g in ranked[:MAX_SUGGESTIONS]]


def build_habit_context(db: Session, user: User) -> str:
    """One-line habit summary for the classifier prompt, e.g.
    `午餐→饮食/支付宝/约32 CNY · 地铁→交通/八达通/约8 HKD`.

    Lets the LLM default account/category for unstated fields, cutting HITL
    rounds. Only groups with an account can default-fill; the amount is a
    hint — never auto-filled. No timezone here (the agent runtime doesn't
    know it), so this is the slot-agnostic mode-or-recent amount.
    """
    groups = _get_groups_cached(db, user)
    parts = []
    for g in sorted(groups, key=lambda g: len(g.amounts), reverse=True):
        if g.account_name is None:
            continue
        target = "/".join(x for x in (g.category_name, g.account_name) if x)
        parts.append(f"{g.subject}→{target}/约{_fmt_amount(_mode_or_recent(g.amounts))} {g.currency}")
        if len(parts) >= 6:
            break
    return " · ".join(parts)


# a category suggestion needs this many prior occurrences (and a clear win
# over the runner-up) before the record flow auto-fills it — below that it
# only reorders the unmatched-category warning list
SUGGEST_STRONG_COUNT = 3


def suggest_category(
    db: Session,
    user_id: int,
    ledger_id: int | None,
    title: str | None,
    merchant: str | None,
    top_n: int = 3,
) -> list[tuple[int, str, int]]:
    """History-based category prediction for a pending record — the category
    counterpart of top_account_options. Ranks categories by occurrence count
    among the ledger's recent expense txns whose title OR merchant matches the
    given one case-insensitively and exactly. Expense-only: income/transfer
    records would draw suggestions from an unrelated pool. Empty when there
    is no history — callers keep their status quo.
    """
    title = (title or "").strip()
    merchant = (merchant or "").strip()
    if not title and not merchant:
        return []
    lookback = datetime.utcnow() - timedelta(days=agent_settings.habit_lookback_days)
    q = (
        db.query(Category.id, Category.name, func.count(Transaction.id).label("c"))
        .join(Transaction, Transaction.category_id == Category.id)
        .filter(
            Transaction.user_id == user_id,
            Transaction.type == TransactionType.expense,
            Transaction.txn_date >= lookback,
        )
    )
    if ledger_id is not None:
        q = q.filter(Transaction.ledger_id == ledger_id)
    conds = []
    if title:
        conds.append(func.lower(Transaction.title) == title.lower())
    if merchant:
        conds.append(func.lower(Transaction.merchant) == merchant.lower())
    rows = (
        q.filter(or_(*conds))
        .group_by(Category.id, Category.name)
        .order_by(func.count(Transaction.id).desc(), Category.id.desc())
        .limit(top_n)
        .all()
    )
    return [(cid, name, c) for cid, name, c in rows]


def strong_suggestion(ranked: list[tuple[int, str, int]]) -> bool:
    """Auto-fill policy: enough repetitions AND a clear winner — a tie means
    the title genuinely maps to two categories and typing is safer."""
    if not ranked:
        return False
    top = ranked[0][2]
    if top < SUGGEST_STRONG_COUNT:
        return False
    return len(ranked) == 1 or top > ranked[1][2]


def top_account_options(
    db: Session, user_id: int, category_name: str | None = None, n: int = 3
) -> list[dict]:
    """Top-N account quick options for the missing-account HITL clarify,
    ranked by usage frequency (scoped to the category when the pending txn
    has one). Accounts never used don't qualify — those stay a type-in."""
    q = (
        db.query(Account.name, func.count(Transaction.id).label("c"))
        .join(Transaction, Transaction.account_id == Account.id)
        .filter(Transaction.user_id == user_id, Account.user_id == user_id)
    )
    if category_name:
        q = q.join(Category, Transaction.category_id == Category.id).filter(
            Category.user_id == user_id, Category.name == category_name
        )
    rows = q.group_by(Account.name).order_by(func.count(Transaction.id).desc()).limit(n).all()
    return [{"label": name, "value": name} for name, _ in rows]


def build_entities(
    db: Session, user: User, tz_offset: int = 0, now_utc: datetime | None = None
) -> list[dict]:
    """Input-assist entities: trigger words mapping to missing-dimension chips.

    Account triggers (name + user aliases) complete with the account's top
    category and that top pattern's amount (never a cross-pattern blend —
    lunch + metro + groceries has no meaningful single price); title triggers
    complete with the pattern's category and time-aware amount. All
    completions are `insert` tokens the frontend appends to the input.
    """
    groups = _get_groups_cached(db, user, now_utc)
    now_local = (now_utc or datetime.utcnow()) - timedelta(minutes=tz_offset)

    def _completion(label: str, kind: str) -> dict:
        return {"label": label, "insert": label, "kind": kind}

    entities = []

    by_account: dict[int, list[_Group]] = defaultdict(list)
    for g in groups:
        if g.account_id is not None:
            by_account[g.account_id].append(g)
    for acc_id, gs in by_account.items():
        top = max(gs, key=lambda g: len(g.amounts))
        amount = _fmt_amount(_group_amount(top, now_local, tz_offset))
        completions = []
        if top.category_name:
            completions.append(_completion(top.category_name, "category"))
        completions.append(_completion(f"{amount} {top.currency}", "amount"))

        account = db.get(Account, acc_id)
        if account is None:
            continue
        triggers = [account.name] + list(account.aliases or [])
        for trigger in dict.fromkeys(triggers):  # dedupe, keep order
            entities.append(
                {"trigger": trigger, "kind": "account", "completions": completions}
            )

    for g in groups:
        completions = []
        if g.category_name:
            completions.append(_completion(g.category_name, "category"))
        amount = _fmt_amount(_group_amount(g, now_local, tz_offset))
        completions.append(_completion(f"{amount} {g.currency}", "amount"))
        entities.append({"trigger": g.subject, "kind": "title", "completions": completions})

    return entities[:MAX_ENTITIES]


def _median_hour(dates: list[datetime]) -> float:
    return median([d.hour + d.minute / 60 for d in dates])


def build_time_hints(
    db: Session, user: User, tz_offset: int, now_utc: datetime | None = None
) -> list[dict]:
    """Patterns historically due around now (monthly > weekly > daily).

    tz_offset follows the JS getTimezoneOffset() convention (minutes to add to
    local time to get UTC): local = UTC - tz_offset. Hints are chips that FILL
    the input — the frontend never auto-sends them.
    """
    now = now_utc or datetime.utcnow()
    now_local = now - timedelta(minutes=tz_offset)

    hints = []
    for g in _get_groups_cached(db, user, now_utc):
        local_dates = [d - timedelta(minutes=tz_offset) for d in g.dates]
        score = 0
        # monthly: ~same day-of-month (dom distance covers prior months; the
        # calendar clause covers the month-wrap case dom 31 → 1)
        monthly = [
            d
            for d in local_dates
            if abs((d.date() - now_local.date()).days) <= 1 or abs(d.day - now_local.day) <= 1
        ]
        if len(monthly) >= HINT_MONTHLY_MIN:
            score = 3
        else:
            weekly = [d for d in local_dates if d.weekday() == now_local.weekday()]
            if len(weekly) >= HINT_WEEKLY_MIN and abs(_median_hour(weekly) - (now_local.hour + now_local.minute / 60)) <= HINT_HOUR_WINDOW:
                score = 2
            elif len(local_dates) >= HINT_DAILY_MIN and abs(_median_hour(local_dates) - (now_local.hour + now_local.minute / 60)) <= HINT_HOUR_WINDOW:
                score = 1
        if score:
            chip = _chip(g, now_local, tz_offset)
            chip["score"] = score
            chip["count"] = len(local_dates)
            hints.append(chip)

    hints.sort(key=lambda h: (h["score"], h["count"]), reverse=True)
    return [{"label": h["label"], "text": h["text"]} for h in hints[:MAX_HINTS]]
