"""Habit-derived suggestions from a user's own transaction history.

Three endpoints share one aggregation layer over recurring expense patterns
(same title + category + account) of the active ledger:

- quick-entry chips for the chat empty state (build_suggestions)
- input-assist entities: trigger word → missing-dimension completions
  (build_entities), e.g. typing "八达通" surfaces a "交通" category chip
- time-of-day hints: patterns historically due around now (build_time_hints)

Everything is deterministic SQL/Python aggregation — no LLM calls. Python-side
aggregation on top of a capped recent-txns fetch keeps it dialect-agnostic
(PG/SQLite) and lets us use the median, which SQL aggregates on SQLite can't.
"""

import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import NamedTuple

from sqlalchemy import func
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
    amounts: list[Decimal]  # original_amounts in `currency` only
    dates: list[datetime]  # txn_date, naive UTC


def _fmt_amount(amount: Decimal) -> str:
    """'30.0000' → '30'; '12.50' → '12.5' — keep chip labels short."""
    return format(amount.normalize(), "f")


def _fetch_groups(db: Session, user: User) -> list[_Group]:
    """Recurring expense patterns of the user's active ledger, newest first."""
    if user.last_ledger_id is None:
        return []

    lookback = datetime.utcnow() - timedelta(days=agent_settings.habit_lookback_days)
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
        # majority currency only — a median across mixed currencies is meaningless
        currency, _ = Counter(t.currency for t in rows).most_common(1)[0]
        amounts = [t.original_amount for t in rows if t.currency == currency]
        groups.append(
            _Group(
                subject=subject,
                category_id=first.category_id,
                category_name=category_names.get(first.category_id),
                account_id=first.account_id,
                account_name=accounts[first.account_id].name if first.account_id in accounts else None,
                currency=currency,
                amounts=amounts,
                dates=[t.txn_date for t in rows],
            )
        )
    return groups


def _get_groups_cached(db: Session, user: User) -> list[_Group]:
    now = time.monotonic()
    hit = _groups_cache.get(user.id)
    if hit and now - hit[0] < agent_settings.habit_cache_ttl_sec:
        return hit[1]
    result = _fetch_groups(db, user)
    _groups_cache[user.id] = (now, result)
    return result


def _chip(group: _Group) -> dict:
    """Sendable quick-entry chip for a pattern (label renders, text sends)."""
    amount = _fmt_amount(median(group.amounts))
    account = group.account_name or ""
    label = f"{group.subject} · {amount} {group.currency}" + (f" · {account}" if account else "")
    text = f"支出 {group.subject} {amount} {group.currency}" + (f" {account}" if account else "")
    return {"label": label, "text": text}


def build_suggestions(db: Session, user: User) -> list[dict]:
    """Recurring-expense quick-entry chips, most frequent habits first."""
    groups = _get_groups_cached(db, user)
    ranked = sorted(
        groups, key=lambda g: (len(g.amounts), max(g.dates)), reverse=True
    )
    return [_chip(g) for g in ranked[:MAX_SUGGESTIONS]]


def build_habit_context(db: Session, user: User) -> str:
    """One-line habit summary for the classifier prompt, e.g.
    `午餐→饮食/支付宝/约32 CNY · 地铁→交通/八达通/约8 HKD`.

    Lets the LLM default account/category for unstated fields, cutting HITL
    rounds. Only groups with an account can default-fill; the median amount
    is a hint — never auto-filled.
    """
    groups = _get_groups_cached(db, user)
    parts = []
    for g in sorted(groups, key=lambda g: len(g.amounts), reverse=True):
        if g.account_name is None:
            continue
        target = "/".join(x for x in (g.category_name, g.account_name) if x)
        parts.append(f"{g.subject}→{target}/约{_fmt_amount(median(g.amounts))} {g.currency}")
        if len(parts) >= 6:
            break
    return " · ".join(parts)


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


def build_entities(db: Session, user: User) -> list[dict]:
    """Input-assist entities: trigger words mapping to missing-dimension chips.

    Account triggers (name + user aliases) complete with the account's top
    category and overall median amount; title triggers complete with the
    pattern's category and median amount. All completions are `insert` tokens
    the frontend appends to the input.
    """
    groups = _get_groups_cached(db, user)

    def _completion(label: str, kind: str) -> dict:
        return {"label": label, "insert": label, "kind": kind}

    entities = []

    by_account: dict[int, list[_Group]] = defaultdict(list)
    for g in groups:
        if g.account_id is not None:
            by_account[g.account_id].append(g)
    for acc_id, gs in by_account.items():
        top = max(gs, key=lambda g: len(g.amounts))
        currency = Counter(g.currency for g in gs).most_common(1)[0][0]
        amounts = [a for g in gs if g.currency == currency for a in g.amounts]
        completions = []
        if top.category_name:
            completions.append(_completion(top.category_name, "category"))
        completions.append(_completion(f"{_fmt_amount(median(amounts))} {currency}", "amount"))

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
        completions.append(
            _completion(f"{_fmt_amount(median(g.amounts))} {g.currency}", "amount")
        )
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
    for g in _get_groups_cached(db, user):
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
            chip = _chip(g)
            chip["score"] = score
            chip["count"] = len(local_dates)
            hints.append(chip)

    hints.sort(key=lambda h: (h["score"], h["count"]), reverse=True)
    return [{"label": h["label"], "text": h["text"]} for h in hints[:MAX_HINTS]]
