"""Scheduled (recurring) txn rules — anchored occurrence math + due-tick recorder.

Occurrence dates are ALWAYS re-derived from ``start_date`` (the anchor), never
iterated from the last fire, so month-end clamping does not drift (Jan 31 →
Feb 28 → Mar 31). ``next_due`` is a cached selector; the truth is the anchor.
"""

import calendar
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agent.config import settings as agent_settings
from app.agent.tools.transactions_tools import RateFetchError, _compute_base
from app.core.config import settings
from app.database import SessionLocal
from app.models.ledger import Ledger
from app.models.scheduled_txn import ScheduledTxn
from app.models.transaction import Transaction

logger = structlog.get_logger()

FREQUENCIES = ("daily", "weekly", "monthly", "quarterly", "yearly")

# anchor→today scan bound (a daily rule anchored 4+ years back would otherwise
# loop long); beyond it the rule's next_due is reset to tomorrow, loudly
_MAX_SCAN_DAYS = 1500


def _add_months(anchor: date, months: int) -> date:
    m = anchor.month - 1 + months
    y = anchor.year + m // 12
    m = m % 12 + 1
    return date(y, m, min(anchor.day, calendar.monthrange(y, m)[1]))


def occurrence(anchor: date, frequency: str, k: int) -> date:
    """The k-th occurrence (k=0 → the anchor itself). monthly/quarterly/yearly
    clamp the anchor day to the target month's length."""
    if frequency == "daily":
        return anchor + timedelta(days=k)
    if frequency == "weekly":
        return anchor + timedelta(weeks=k)
    if frequency == "monthly":
        return _add_months(anchor, k)
    if frequency == "quarterly":
        return _add_months(anchor, 3 * k)
    if frequency == "yearly":
        return _add_months(anchor, 12 * k)
    raise ValueError(f"unknown frequency: {frequency!r}")


def compute_next_due(anchor: date, frequency: str, today: date) -> date:
    """First occurrence STRICTLY after ``today``: an anchor in the future
    fires on the anchor day itself; an anchor of today/past fires one period
    out — creation never back-fills."""
    k = 0
    d = anchor
    while d <= today:
        k += 1
        if k > _MAX_SCAN_DAYS:
            raise ValueError(
                f"anchor {anchor} too far in the past for {frequency}; reset start_date")
        d = occurrence(anchor, frequency, k)
    return d


def occurrences_between(rule: ScheduledTxn, first: date, last: date) -> list[date]:
    """Anchor-derived occurrences within [first, last], oldest-first. Raises
    ValueError when the anchor is older than the scan bound."""
    out: list[date] = []
    k = 0
    d = rule.start_date
    while d < first:
        k += 1
        if k > _MAX_SCAN_DAYS:
            raise ValueError(
                f"anchor {rule.start_date} too far before {first} for "
                f"{rule.frequency}; reset start_date")
        d = occurrence(rule.start_date, rule.frequency, k)
    while d <= last:
        out.append(d)
        k += 1
        d = occurrence(rule.start_date, rule.frequency, k)
    return out


def local_today() -> date:
    """Calendar day in USER_TIMEZONE — the recurrence day boundary (same
    wall-clock convention as the import pipeline)."""
    return datetime.now(ZoneInfo(agent_settings.user_timezone)).date()


def _record_occurrence(db: Session, rule: ScheduledTxn, due: date) -> Transaction:
    """Build the txn for one occurrence; caller commits it together with the
    rule's next_due advance (atomic: both or neither). Raises RateFetchError
    when a cross-currency rule has no usable rate — the caller retries next
    tick instead of converting wrong."""
    ledger = db.get(Ledger, rule.ledger_id)
    base_currency = ((ledger.currency if ledger else None) or settings.BASE_CURRENCY).upper()
    cur = (rule.currency or "").upper()
    rate, base_amount = _compute_base(rule.amount, cur, base_currency, None, due.isoformat())
    tx = Transaction(
        type=rule.type,
        ledger_id=rule.ledger_id,
        category_id=rule.category_id,
        user_id=rule.user_id,
        account_id=rule.account_id,
        original_amount=rule.amount,
        currency=cur,
        exchange_rate=rate,
        base_amount=base_amount,
        base_currency=base_currency,
        foreign_currency=(cur if cur != base_currency else None),
        foreign_currency_rate=(rate if cur != base_currency else None),
        title=rule.title or ("定期收入" if rule.type == "income" else "定期支出"),
        notes=f"定时自动记账 #{rule.id}",
        # date-only passthrough — the import pipeline's storage convention
        txn_date=datetime(due.year, due.month, due.day),
    )
    db.add(tx)
    return tx


def run_due_schedules(now: datetime | None = None) -> int:
    """Record every occurrence that has come due; returns the txn count.

    Single-instance contract (docker-compose runs one backend replica): no
    row locking. Each txn insert commits together with its rule's next_due
    advance, so a crash retries unfired occurrences on the next tick.
    """
    today = (now or datetime.now(ZoneInfo(agent_settings.user_timezone))).date()
    db: Session = SessionLocal()
    recorded = 0
    try:
        rules = db.query(ScheduledTxn).filter(ScheduledTxn.next_due <= today).all()
        for rule in rules:
            try:
                recorded += _run_rule(db, rule, today)
            except IntegrityError as exc:
                # one broken rule (e.g. dangling FK) must not block the rest
                db.rollback()
                logger.error("scheduled_rule_failed", rule_id=rule.id, error=str(exc))
            except ValueError as exc:
                # anchor impossibly old — reset loudly, don't spin every tick
                db.rollback()
                logger.error("scheduled_scan_overflow", rule_id=rule.id,
                             start_date=str(rule.start_date), error=str(exc))
                rule.next_due = today + timedelta(days=1)
                db.commit()
    finally:
        db.close()
    return recorded


def _run_rule(db: Session, rule: ScheduledTxn, today: date) -> int:
    """Fire one rule's due occurrences; returns how many txns landed."""
    window = occurrences_between(rule, rule.next_due, today)
    if not window:
        # cached next_due off-sequence (invariant break) — re-derive from anchor
        rule.next_due = compute_next_due(rule.start_date, rule.frequency, today)
        db.commit()
        return 0
    cap = agent_settings.scheduled_catchup_max
    over = len(window) - cap
    if over > 0:
        logger.warning("scheduled_occurrences_dropped", rule_id=rule.id,
                       dropped=over, oldest=str(window[0]), newest=str(window[-1]))
        window = window[over:]
        rule.next_due = window[0]
        db.commit()
    recorded = 0
    for due in window:
        try:
            _record_occurrence(db, rule, due)
        except RateFetchError as exc:
            # transient fetch gap → retry this occurrence next tick; a
            # permanently dead pair ages out via the drop cap above. No
            # rollback needed — the raise happens before any db.add.
            logger.warning("scheduled_rate_unavailable", rule_id=rule.id,
                           due=str(due), error=str(exc))
            break
        rule.next_due = compute_next_due(rule.start_date, rule.frequency, due)
        db.commit()
        recorded += 1
        logger.info("scheduled_txn_recorded", rule_id=rule.id,
                    tx_date=str(due), amount=str(rule.amount), currency=rule.currency)
    return recorded
