"""Statement reconciliation — normalize LLM-extracted statement entries.

Pure functions on the extraction JSON (no LLM, no DB): direction inference
(balance delta > column header > flag), amount/date parsing, running-balance
validation, kind filtering, period derivation.

User-perspective sign semantics (verified against real HSBC/Hang Seng
statements) are polarity-independent: CR / trailing-minus / "+" = income
side, DR / leading-minus = expense side. Only the running-balance mapping
depends on the account side: a savings balance rising is income, a credit
card balance rising is new debt (expense).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

# kind values that never take part in expense/income matching — repayment is
# transfer semantics, fees/interest get their own handling (design §4)
EXCLUDED_KINDS = frozenset({"repayment", "fee", "interest"})

DEFAULT_MAX_ENTRIES = 100

# how far past the stated period an entry date may sit before normalize
# flags it out_of_period; match widens its txn pool by the same tolerance
PERIOD_TOLERANCE_DAYS = 7

# Balance-delta tolerance: exact decimals expected, 0.01 absorbs float-dust
# from OCR'd statements without swallowing real mismatches.
_BALANCE_TOLERANCE = Decimal("0.01")

_MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}

# Leading date forms: 2026-09-28 / 2026/9/28 / 2026.9.28 / 2026年9月28日
_RE_YMD = re.compile(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?")
# 28.09.2026 / 28-09-2026 (HK/EU day-first with full year)
_RE_DMY = re.compile(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})")
# 14 AUG 2026 / 29 Sep 2026 / "14AUG" compact / "29 Sep" bare
_RE_DMON = re.compile(r"(\d{1,2})\s*([A-Za-z]{3,9})\.?\s*(\d{4})?")
# 09-28 / 09/28 — month-first, year-less (design §3.2)
_RE_MD = re.compile(r"^(\d{1,2})[-/](\d{1,2})$")

# Amount noise: currency codes/symbols and separators around the digits.
# Unlisted codes fall through to row-drop — extend when new banks appear.
_AMOUNT_STRIP = re.compile(r"(?i)(HKD|USD|CNY|RMB|JPY|EUR|GBP|AUD|CAD|SGD|NTD|NZD|CHF|MOP|THB|KRW)|[HK$€£¥]|[\s,]")


@dataclass
class StmtEntry:
    type: str                       # "expense" | "income" (user perspective)
    amount: Decimal
    currency: str | None
    trade_date: date | None
    post_date: date | None
    merchant: str
    notes: str
    kind: str
    # match date: trade_date ?? post_date (user records trade dates)
    date: date | None = None
    # qualify the entry: any of these routes it to the uncertain bucket
    dir_conflict: bool = False
    balance_mismatch: bool = False
    currency_missing: bool = False
    date_unparsed: bool = False
    out_of_period: bool = False
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def suspect(self) -> bool:
        return any((self.dir_conflict, self.balance_mismatch, self.currency_missing,
                    self.date_unparsed, self.out_of_period))


@dataclass
class NormalizedStatement:
    doc_type: str
    is_credit_card: bool
    bank: str
    card_last4: str
    period_start: date | None
    period_end: date | None
    period_derived: bool
    entries: list[StmtEntry] = field(default_factory=list)
    excluded: list[StmtEntry] = field(default_factory=list)
    truncated_entries: bool = False


def parse_amount(raw: str | float | int) -> tuple[Decimal | None, str | None]:
    """Split a raw statement amount into (abs value, credit/debit flag).

    Flag semantics (user perspective, polarity-independent): "CR", trailing
    "-", "+" → credit/income side; "DR", leading "-" → debit/expense side.
    Returns (None, None) when no number survives cleaning.
    """
    if raw is None:
        return None, None
    text = str(raw).strip()
    if not text:
        return None, None

    flag: str | None = None
    if m := re.search(r"(?i)(\d)\s*(CR|DR)\.?$", text):
        flag = m.group(2).upper()
    elif re.search(r"\d\s*-$", text):
        flag = "CR"  # trailing minus = credit notation (Hang Seng card payments)
    elif re.search(r"\d\s*\+$", text):
        flag = "+"
    if flag in ("CR", "DR"):
        text = re.sub(r"(?i)\s*(CR|DR)\.?$", "", text)

    cleaned = _AMOUNT_STRIP.sub("", text)
    debit_minus = cleaned.startswith("-")
    cleaned = cleaned.lstrip("+-").rstrip("+-")
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None, None
    if flag is None:
        flag = "-" if debit_minus else None
    return abs(value), flag


def _infer_year(month: int, period: tuple[date, date] | None) -> int:
    """Year for a year-less date: the statement period's year; a month too
    far past the period end belongs to the previous year (Dec entry on a
    Sep statement = last Dec)."""
    if period is None:
        return datetime.utcnow().year
    year = period[1].year
    if month > period[1].month + 1:
        year -= 1
    return year


def parse_stmt_date(
    raw: str | None, period: tuple[date, date] | None
) -> date | None:
    """Parse one statement date cell into a date; None when unrecognized."""
    if not raw:
        return None
    text = str(raw).strip()

    if m := _RE_YMD.search(text):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    elif m := _RE_DMY.search(text):
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    elif m := _RE_DMON.search(text):
        d, mon = int(m.group(1)), m.group(2)[:3].upper()
        if mon not in _MONTHS:
            return None
        mo = _MONTHS[mon]
        y = int(m.group(3)) if m.group(3) else _infer_year(mo, period)
    else:
        m = _RE_MD.match(text)
        if not m:
            return None
        mo, d = int(m.group(1)), int(m.group(2))
        y = _infer_year(mo, period)
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def _balance_delta_sign(entry_type: str, is_credit_card: bool) -> int:
    # savings: income raises the balance; card: expense raises the debt
    if is_credit_card:
        return 1 if entry_type == "expense" else -1
    return 1 if entry_type == "income" else -1


def _direction_from_flag(flag: str | None) -> str | None:
    if flag in ("CR", "+"):
        return "income"
    if flag in ("DR", "-"):
        return "expense"
    return None


def normalize_statement_entries(
    extraction: dict[str, Any],
    *,
    max_entries: int = DEFAULT_MAX_ENTRIES,
) -> NormalizedStatement:
    """Normalize the LLM extraction JSON into typed entries + flags.

    Direction priority: running-balance delta > col_direction > amount/flag
    sign; disagreement between available signals marks dir_conflict (entry
    routes to uncertain). kind ∈ {repayment, fee, interest} → excluded.
    """
    if max_entries < 1:
        raise ValueError(f"max_entries must be >= 1, got {max_entries}")

    meta = extraction.get("statement_meta") or {}
    doc_type = extraction.get("doc_type") or "other"
    is_credit_card = doc_type == "credit_card_statement"

    period: tuple[date, date] | None = None
    p_start = parse_stmt_date(meta.get("period_start"), None)
    p_end = parse_stmt_date(meta.get("period_end"), None)
    if p_start and p_end:
        period = (p_start, p_end)

    result = NormalizedStatement(
        doc_type=doc_type,
        is_credit_card=is_credit_card,
        bank=(meta.get("bank") or "").strip(),
        card_last4=(meta.get("card_last4") or "").strip()[-4:],
        period_start=p_start,
        period_end=p_end,
        period_derived=False,
    )

    raw_entries = extraction.get("entries") or []
    kept = 0
    # running balance per currency chain — advances on EVERY kept row
    # (excluded included) so a skipped repayment doesn't tear the chain
    seen: dict[str, Decimal] = {}
    prev_date: date | None = None

    for raw in raw_entries:
        if kept >= max_entries:
            result.truncated_entries = True
            break
        amount, amount_flag = parse_amount(raw.get("raw_amount"))
        if amount is None:
            continue  # unparsable row (header noise) — drop, LLM drift safety

        currency = (raw.get("currency") or meta.get("currency") or "").upper() or None
        raw_td, raw_pd = raw.get("trade_date"), raw.get("post_date")
        trade = parse_stmt_date(raw_td, period)
        post = parse_stmt_date(raw_pd, period)
        if trade is None and post is None:
            if raw_td or raw_pd:
                date_unparsed = True   # present but garbage — never inherit silently
            else:
                trade = prev_date     # vertically merged date cell
                date_unparsed = prev_date is None
        else:
            date_unparsed = False
        match_date = trade or post
        prev_date = match_date

        entry = StmtEntry(
            type="expense",  # replaced by inference below; unsigned card rows keep it
            amount=amount,
            currency=currency,
            trade_date=trade,
            post_date=post,
            date=match_date,
            merchant=(raw.get("merchant") or "").strip(),
            notes=(raw.get("notes") or "").strip(),
            kind=(raw.get("kind") or "other"),
            currency_missing=currency is None,
            date_unparsed=date_unparsed,
            raw=raw,
        )
        if trade and post and post != trade:
            entry.notes = f"{entry.notes} 入账 {post.isoformat()}".strip()
        kept += 1

        balance_raw = raw.get("balance_after")
        balance = _signed_balance(balance_raw, is_credit_card)
        prev_balance = seen.get(entry.currency) if (balance is not None and entry.currency) else None
        delta = 0
        if balance is not None and entry.currency and prev_balance is not None and amount > 0:
            delta = 1 if balance > prev_balance else (-1 if balance < prev_balance else 0)

        if entry.kind in EXCLUDED_KINDS:
            result.excluded.append(entry)
        else:
            result.entries.append(entry)
            _infer_direction(entry, delta, is_credit_card, amount_flag)
            if prev_balance is not None and amount > 0:
                expected = entry.amount * _balance_delta_sign(entry.type, is_credit_card)
                if abs((balance - prev_balance) - expected) > _BALANCE_TOLERANCE:
                    entry.balance_mismatch = True
        if balance is not None and entry.currency:
            seen[entry.currency] = balance

    if period is None and result.entries:
        dates = [e.date for e in result.entries if e.date]
        if dates:
            result.period_start, result.period_end = min(dates), max(dates)
            result.period_derived = True
            period = (result.period_start, result.period_end)
    if period:
        lo = date.fromordinal(period[0].toordinal() - PERIOD_TOLERANCE_DAYS)
        hi = date.fromordinal(period[1].toordinal() + PERIOD_TOLERANCE_DAYS)
        for e in result.entries:
            if e.date and not (lo <= e.date <= hi):
                e.out_of_period = True
    return result


def _signed_balance(raw: Any, is_credit_card: bool) -> Decimal | None:
    """Balance with its sign restored: leading minus, savings DR suffix and
    card CR suffix all mean negative (overdraft / credit balance)."""
    if raw is None:
        return None
    text = str(raw).strip()
    value, flag = parse_amount(text)
    if value is None:
        return None
    negative = (
        text.startswith("-")
        or (flag == "DR" and not is_credit_card)
        or (flag == "CR" and is_credit_card)
    )
    return -value if negative else value


def _infer_direction(entry: StmtEntry, delta: int, is_credit_card: bool,
                     amount_flag: str | None) -> None:
    """Set entry.type by signal priority; disagreements flag dir_conflict."""
    flag_dir = _direction_from_flag(entry.raw.get("flag")) or _direction_from_flag(amount_flag)

    signals: list[tuple[int, str | None]] = []
    if delta:
        mapped = ("expense" if delta > 0 else "income") if is_credit_card else (
            "income" if delta > 0 else "expense"
        )
        signals.append((0, mapped))
    col = entry.raw.get("col_direction")
    if col in ("income", "expense"):
        signals.append((1, col))
    if flag_dir:
        signals.append((2, flag_dir))
    if not signals:
        return  # unsigned card purchase row: default expense stands

    primary = min(signals, key=lambda s: s[0])[1]
    entry.type = primary
    if any(direction != primary for _, direction in signals):
        entry.dir_conflict = True
