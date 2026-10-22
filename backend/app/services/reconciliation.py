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

import difflib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from app.agent.i18n import tr
from app.models.account import Account
from app.models.transaction import Transaction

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
    number: str | None = None   # full card/account number, spaces stripped
    entries: list[StmtEntry] = field(default_factory=list)
    excluded: list[StmtEntry] = field(default_factory=list)
    truncated_entries: bool = False


# synthetic post-date suffix appended by normalize_statement_entries when
# post ≠ trade — mechanical provenance, not label material
_RE_POST_DATE_NOTE = re.compile(r"\s*入账 \d{4}-\d{2}-\d{2}$")


def strip_post_date_note(notes: str) -> str:
    return _RE_POST_DATE_NOTE.sub("", notes or "").strip()


def entry_label(entry: StmtEntry, fallback: str) -> str:
    """One-line report label: exports without a counterparty column carry
    their only semantic content in notes."""
    notes = strip_post_date_note(entry.notes)
    if notes:
        tag = notes[:40]
        return f"{entry.merchant}〔{tag}〕" if entry.merchant else tag
    return entry.merchant or fallback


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
        number=(meta.get("account_number") or "").replace(" ", "").strip() or None,
        period_start=p_start,
        period_end=p_end,
        period_derived=False,
    )

    raw_entries = extraction.get("entries") or []
    kept = 0
    # running balance per currency chain — advances on EVERY kept row
    # (excluded included); B/F opening balances anchor the FIRST row
    seen: dict[str, Decimal] = {}
    for _cur, _raw in (meta.get("opening_balances") or {}).items():
        _bal = _signed_balance(_raw, is_credit_card)
        if _bal is not None:
            seen[str(_cur).upper()] = _bal
    # amounts since the last printed balance cell — sparse tables print one
    # balance per row GROUP, so a row's delta covers everything since the
    # previous printed balance (design §3.2, HSBC One 24-Aug group)
    pending: dict[str, Decimal] = {}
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
        carried = pending.get(entry.currency, Decimal("0")) if entry.currency else Decimal("0")
        # the balance tier only decides direction for a SOLO row — when the
        # printed balance spans a multi-row group, its delta is the group sum
        solo_row = balance is not None and carried == 0
        delta = 0
        if solo_row and prev_balance is not None and amount > 0:
            delta = 1 if balance > prev_balance else (-1 if balance < prev_balance else 0)

        if entry.kind in EXCLUDED_KINDS:
            result.excluded.append(entry)
            # excluded rows still move the chain — provisional direction from
            # column/flag signals (no balance tier available for them)
            t = entry.raw.get("col_direction")
            if t not in ("income", "expense"):
                t = _direction_from_flag(entry.raw.get("flag")) or _direction_from_flag(amount_flag) or "expense"
        else:
            result.entries.append(entry)
            _infer_direction(entry, delta, is_credit_card, amount_flag)
            t = entry.type
        signed = amount * _balance_delta_sign(t, is_credit_card) if amount else Decimal("0")
        if entry.currency:
            if balance is not None:
                if prev_balance is not None and amount > 0:
                    # sparse tables: this printed balance covers the whole
                    # group since the previous printed balance
                    if abs((balance - prev_balance) - (carried + signed)) > _BALANCE_TOLERANCE:
                        entry.balance_mismatch = True
                seen[entry.currency] = balance
                pending[entry.currency] = Decimal("0")
            else:
                pending[entry.currency] = carried + signed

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


# ═════════════════════════════ match layer (step 2b) ═════════════════════════


@dataclass
class TxnSnap:
    """Read-only snapshot of one user transaction (pool rows outlive the db
    session — the node formats these after match_statement returns)."""

    id: int
    type: str
    txn_date: date
    amount: Decimal
    currency: str
    base_amount: Decimal | None
    merchant: str
    title: str
    account_id: int | None
    account_name: str = ""   # display only (mismatch details name both sides)


@dataclass
class MatchPair:
    entry: StmtEntry
    txn: TxnSnap


@dataclass
class MismatchCandidate:
    kind: str            # direction|currency|amount|date|duplicate|account
    entry: StmtEntry
    txn: TxnSnap
    detail: str          # one-line 账单 vs 记录 summary for the report
    fix: dict[str, Any]  # proposed update payload — applied only on confirm


@dataclass
class EnrichmentCandidate:
    txn: TxnSnap
    mode: str            # "fill" (merchant empty) | "note" (differs, keep both)
    merchant: str


@dataclass
class MatchResult:
    matched: list[MatchPair] = field(default_factory=list)
    missing: list[StmtEntry] = field(default_factory=list)
    mismatches: list[MismatchCandidate] = field(default_factory=list)
    uncertain: list[tuple[StmtEntry, str]] = field(default_factory=list)
    reverse_diff: list[tuple[TxnSnap, str]] = field(default_factory=list)
    enrichment: list[EnrichmentCandidate] = field(default_factory=list)


def _snap(t: Transaction) -> TxnSnap:
    return TxnSnap(
        id=t.id,
        type=t.type,
        txn_date=t.txn_date.date(),
        amount=t.original_amount,
        currency=(t.currency or "").upper(),
        base_amount=t.base_amount,
        merchant=(t.merchant or "").strip(),
        title=(t.title or "").strip(),
        account_id=t.account_id,
    )


def _norm_label(s: str | None) -> str:
    return re.sub(r"[\s\W]+", "", (s or "").lower(), flags=re.UNICODE)


def _merchant_sim(entry: StmtEntry, txn: TxnSnap) -> float:
    """Best fuzzy similarity between the statement merchant and the record's
    merchant/title labels; 0 when either side has nothing to compare."""
    probe = _norm_label(entry.merchant)
    if not probe:
        return 0.0
    return max(
        (difflib.SequenceMatcher(None, probe, _norm_label(lbl)).ratio()
         for lbl in (txn.merchant, txn.title) if _norm_label(lbl)),
        default=0.0,
    )


def _days_apart(a: date, b: date) -> int:
    return abs((a - b).days)


def _window_days(entry: StmtEntry, date_buffer: int, post_buffer: int) -> int:
    # user records trade dates: entries dated by post date only get the wide
    # window — posting lag is not an error (design §4)
    return post_buffer if entry.trade_date is None else date_buffer


def _suspect_reason(e: StmtEntry, lang: str = "zh") -> str:
    if e.dir_conflict:
        return tr(lang, "rec.suspect_dir_conflict")
    if e.balance_mismatch:
        return tr(lang, "rec.suspect_balance")
    if e.currency_missing:
        return tr(lang, "rec.suspect_currency_missing")
    if e.date_unparsed:
        return tr(lang, "rec.suspect_date_unparsed")
    return tr(lang, "rec.suspect_out_of_period")


def match_statement(
    db: Any,
    user_id: int,
    normalized: NormalizedStatement,
    stmt_account_ids: set[int] | None = None,
    *,
    date_buffer_days: int = 2,
    post_date_buffer_days: int = 5,
    merchant_threshold: float = 0.6,
    reverse_diff_account_ids: set[int] | None = None,
    lang: str = "zh",
) -> MatchResult:
    """Match normalized statement entries against the user's records.

    Any data change surfaces as a candidate — nothing here writes; the node
    applies fixes only after user confirmation. stmt_account_ids scopes the
    account-mismatch demotion (multi-currency statements resolve to several
    accounts, design §3.2b); matching itself stays account-agnostic
    (商户/账户都是弱信号, design §4). reverse_diff_account_ids separately scopes
    the reverse-diff (None = none): the PDF path passes its statement
    accounts, the ledger-import path never does — a channel bill doesn't
    cover non-channel card usage, so "recorded but not on the bill" would
    false-positive there.
    """
    result = MatchResult()
    if normalized.period_start is None or normalized.period_end is None:
        for e in normalized.entries:
            result.uncertain.append((e, tr(lang, "rec.uncertain_no_period")))
        return result

    pool_start = datetime.combine(
        normalized.period_start - timedelta(days=max(post_date_buffer_days, PERIOD_TOLERANCE_DAYS)),
        time.min,
    )
    pool_end = datetime.combine(
        normalized.period_end + timedelta(days=max(post_date_buffer_days, PERIOD_TOLERANCE_DAYS)),
        time.max,
    )
    pool = [
        _snap(t)
        for t in db.query(Transaction)
        .filter(
            Transaction.user_id == user_id,
            Transaction.type.in_(("expense", "income")),
            Transaction.txn_date >= pool_start,
            Transaction.txn_date <= pool_end,
        )
        .order_by(Transaction.id)
        .all()
    ]
    _names = {a.id: a.name for a in db.query(Account).filter(Account.user_id == user_id).all()}
    for _t in pool:
        _t.account_name = _names.get(_t.account_id or -1, "")
    consumed: set[int] = set()
    # txns cited by uncertain pairings — excluded from reverse-diff but NOT
    # consumed: a near-match must stay pairable for a later exact entry
    referenced: set[int] = set()

    clean: list[StmtEntry] = []
    for e in normalized.entries:
        if e.suspect:
            result.uncertain.append((e, _suspect_reason(e)))
        else:
            clean.append(e)

    def tier1_candidates(e: StmtEntry) -> list[TxnSnap]:
        w = _window_days(e, date_buffer_days, post_date_buffer_days)
        return [
            t for t in pool
            if t.id not in consumed
            and t.type == e.type
            and t.currency == e.currency
            and t.amount == e.amount
            and _days_apart(t.txn_date, e.date) <= w
        ]

    # ── Tier-1: exact (amount+currency+type) greedy one-to-one ──
    # fewest candidates first — the most identifiable entries claim their txns
    for e in sorted(clean, key=lambda e: (len(tier1_candidates(e)), e.date)):
        cands = tier1_candidates(e)
        if not cands:
            continue
        best = max(
            cands,
            key=lambda t: (-_days_apart(t.txn_date, e.date), _merchant_sim(e, t)),
        )
        consumed.add(best.id)
        result.matched.append(MatchPair(e, best))

    # ── account-mismatch demotion: a cross-account exact match on the
    # statement's own entry is the wrong-account record signal (记在微信、
    # 实际走了卡) — demote from matched to a confirm-gated fix candidate
    if stmt_account_ids:
        kept: list[MatchPair] = []
        for p in result.matched:
            if p.txn.account_id not in stmt_account_ids:
                result.mismatches.append(MismatchCandidate(
                    kind="account", entry=p.entry, txn=p.txn,
                    detail=tr(lang, "rec.detail_other_account", tx_id=p.txn.id),
                    fix={"account_move": True},
                ))
            else:
                kept.append(p)
        result.matched = kept

    paired_entries = {id(p.entry) for p in result.matched} | {
        id(m.entry) for m in result.mismatches
    }

    # ── duplicate detection: leftover txn same amount+window+merchant as a
    # tier-1 pair → the record probably exists twice
    for p in result.matched:
        w = _window_days(p.entry, date_buffer_days, post_date_buffer_days)
        leftovers = [
            t for t in pool
            if t.id not in consumed
            and t.type == p.entry.type
            and t.currency == p.entry.currency
            and t.amount == p.entry.amount
            and _days_apart(t.txn_date, p.entry.date) <= w
            and _merchant_sim(p.entry, t) >= merchant_threshold
        ]
        for t in leftovers:
            consumed.add(t.id)
            result.mismatches.append(MismatchCandidate(
                kind="duplicate", entry=p.entry, txn=t,
                detail=tr(lang, "rec.detail_duplicate", tx_id=p.txn.id),
                fix={"delete": t.id},
            ))

    # ── mismatch pairing: unmatched entries × unconsumed txns ──
    available = [t for t in pool if t.id not in consumed]
    for e in clean:
        if id(e) in paired_entries:
            continue
        cand = _find_mismatch(
            e, available, normalized,
            date_buffer_days=date_buffer_days,
            post_date_buffer_days=post_date_buffer_days,
            merchant_threshold=merchant_threshold,
            lang=lang,
        )
        if cand is not None:
            consumed.add(cand.txn.id)
            available = [t for t in available if t.id != cand.txn.id]
            paired_entries.add(id(e))
            result.mismatches.append(cand)
            continue
        w = _window_days(e, date_buffer_days, post_date_buffer_days)
        near = [
            t for t in available
            if t.type == e.type
            and t.currency != e.currency
            and _days_apart(t.txn_date, e.date) <= w
            and t.amount and e.amount
            and abs(t.amount - e.amount) / max(e.amount, Decimal("0.01")) <= Decimal("0.005")
        ]
        if near:
            referenced.add(near[0].id)
            paired_entries.add(id(e))
            result.uncertain.append((e, tr(lang, "rec.uncertain_near_amount", tx_id=near[0].id)))
        elif e.trade_date is None:
            # post-dated entry, same-amount record inside the period but beyond
            # the wide window: posting lag beyond expectation or a real miss —
            # ambiguous, keep it out of the record-suggestion path
            lagged = [
                t for t in available
                if t.type == e.type and t.currency == e.currency and t.amount == e.amount
                and normalized.period_start <= t.txn_date <= normalized.period_end
            ]
            if lagged:
                referenced.add(lagged[0].id)
                paired_entries.add(id(e))
                result.uncertain.append((e, tr(lang, "rec.uncertain_lagged", tx_id=lagged[0].id)))
            else:
                result.missing.append(e)
        else:
            result.missing.append(e)

    # ── reverse-diff: recorded on the reverse-diff accounts, inside the
    # period, consumed by nothing — informational only (design §4) ──
    if reverse_diff_account_ids:
        lo = normalized.period_start - timedelta(days=post_date_buffer_days)
        hi = normalized.period_end
        tail_start = normalized.period_end - timedelta(days=post_date_buffer_days)
        for t in pool:
            if t.id in consumed or t.id in referenced or t.account_id not in reverse_diff_account_ids:
                continue
            if not (lo <= t.txn_date <= hi):
                continue  # after period end = next statement's business
            if t.txn_date < normalized.period_start:
                label = "boundary"       # 边界过账，可能属上/本期
            elif t.txn_date >= tail_start:
                label = "next_statement"  # 月末交易可能延至下期入账
            else:
                label = "unmatched"
            result.reverse_diff.append((t, label))
    result.reverse_diff.sort(key=lambda p: p[0].txn_date)

    # ── enrichment candidates: fill-if-empty merchant, note-if-different ──
    for p in result.matched:
        m = p.entry.merchant
        if not m:
            continue
        if not p.txn.merchant:
            result.enrichment.append(EnrichmentCandidate(p.txn, "fill", m))
        elif _norm_label(m) != _norm_label(p.txn.merchant):
            result.enrichment.append(EnrichmentCandidate(p.txn, "note", m))

    return result


def _find_mismatch(
    e: StmtEntry,
    txns: list[TxnSnap],
    normalized: NormalizedStatement,
    *,
    date_buffer_days: int,
    post_date_buffer_days: int,
    merchant_threshold: float,
    lang: str = "zh",
) -> MismatchCandidate | None:
    """Best wrong-field pairing for one unmatched entry (design §4 table).
    Strong (exact-amount) kinds first; the weak date kind demands a unique
    candidate — recurring same-amount subscriptions must not misfire."""
    w = _window_days(e, date_buffer_days, post_date_buffer_days)
    window_txns = [t for t in txns if _days_apart(t.txn_date, e.date) <= w]

    for t in window_txns:
        if t.type != e.type and t.currency == e.currency and t.amount == e.amount:
            return MismatchCandidate(
                kind="direction", entry=e, txn=t,
                detail=tr(lang, "rec.detail_direction", e_type=e.type, t_type=t.type, tx_id=t.id),
                fix={"type": e.type},
            )
    for t in window_txns:
        if (
            t.type == e.type and t.currency != e.currency and t.amount == e.amount
            and e.currency
        ):
            return MismatchCandidate(
                kind="currency", entry=e, txn=t,
                detail=tr(lang, "rec.detail_currency", e_amount=e.amount, e_cur=e.currency, t_amount=t.amount, t_cur=t.currency, tx_id=t.id),
                fix={"currency": e.currency},
            )
    scored = [
        (t, _merchant_sim(e, t))
        for t in window_txns
        if t.type == e.type and t.currency == e.currency and t.amount != e.amount
    ]
    scored = [(t, s) for t, s in scored if s >= merchant_threshold]
    if scored:
        t, sim = max(scored, key=lambda ts: (ts[1], -_days_apart(ts[0].txn_date, e.date)))
        return MismatchCandidate(
            kind="amount", entry=e, txn=t,
            detail=tr(lang, "rec.detail_amount", e_amount=e.amount, t_amount=t.amount, t_cur=t.currency, tx_id=t.id),
            fix={"original_amount": e.amount},
        )

    # weak: same amount+merchant, date outside the window but inside the
    # period, exactly one candidate, trade-dated entry only
    if e.trade_date is not None and e.merchant:
        outside = [
            t for t in txns
            if t.type == e.type and t.currency == e.currency and t.amount == e.amount
            and normalized.period_start <= t.txn_date <= normalized.period_end
            and _merchant_sim(e, t) >= merchant_threshold
        ]
        if len(outside) == 1:
            t = outside[0]
            return MismatchCandidate(
                kind="date", entry=e, txn=t,
                detail=tr(lang, "rec.detail_date", e_date=e.date, t_date=t.txn_date, tx_id=t.id),
                fix={"txn_date": datetime.combine(e.date, time.min)},
            )
    return None
