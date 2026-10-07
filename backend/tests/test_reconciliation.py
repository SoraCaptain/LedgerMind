"""reconciliation.normalize — direction/date/amount normalization (step 2a).

Inputs are LLM-extraction-shaped dicts (what _safe_json yields); all cases
derive from the four real HSBC/Hang Seng statement samples.
"""

from decimal import Decimal

import pytest

from app.services.reconciliation import (
    normalize_statement_entries,
    parse_amount,
    parse_stmt_date,
)

PERIOD = {"period_start": "2026-09-01", "period_end": "2026-09-30"}


def _ext(entries, **meta):
    return {
        "doc_type": meta.pop("doc_type", "bank_statement"),
        "statement_meta": {**PERIOD, "currency": "HKD", **meta},
        "entries": entries,
    }


# ── parse_amount ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,value,flag", [
    ("-123.45", Decimal("123.45"), "-"),
    ("1,571.90-", Decimal("1571.90"), "CR"),      # trailing minus = credit
    ("6,618.44CR", Decimal("6618.44"), "CR"),
    ("2,383.80DR", Decimal("2383.80"), "DR"),
    ("HK$1,234.00", Decimal("1234.00"), None),
    ("40,232", Decimal("40232"), None),            # JPY zero-decimal
    ("751.2", Decimal("751.2"), None),             # one-decimal interest
    ("100.00+", Decimal("100.00"), "+"),
    ("", None, None),
    ("N/A", None, None),
])
def test_parse_amount_variants(raw, value, flag):
    assert parse_amount(raw) == (value, flag)


# ── parse_stmt_date ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("2026-09-28", "2026-09-28"),
    ("2026/9/28", "2026-09-28"),
    ("2026年9月28日", "2026-09-28"),
    ("28.09.2026", "2026-09-28"),
    ("14 AUG 2026", "2026-08-14"),
    ("29 Sep 2026", "2026-09-29"),
    ("14AUG", "2026-08-14"),                       # compact, year from period
    ("29 Sep", "2026-09-29"),
    ("09-28", "2026-09-28"),                       # month-first, year-less
    ("14DEC", "2025-12-14"),                       # cross-year inference
    ("garbage", None),
    (None, None),
])
def test_parse_date_variants(raw, expected):
    period = (parse_stmt_date("2026-09-01", None), parse_stmt_date("2026-09-30", None))
    got = parse_stmt_date(raw, period)
    assert (got.isoformat() if got else None) == expected


# ── direction inference ─────────────────────────────────────────────────────

def test_direction_from_signs_and_flags():
    res = normalize_statement_entries(_ext([
        {"raw_amount": "-130.11", "merchant": "CCB"},
        {"raw_amount": "1,571.90-", "merchant": "AUTOPAY"},
        {"raw_amount": "500.00CR", "merchant": "REFUND"},
        {"raw_amount": "250.00DR", "merchant": "CHARGE"},
        {"raw_amount": "345.20", "merchant": "GENKI SUSHI"},  # unsigned card row
    ], doc_type="credit_card_statement"))
    types = [e.type for e in res.entries]
    assert types == ["expense", "income", "income", "expense", "expense"]
    assert not any(e.dir_conflict for e in res.entries)


def test_direction_column_beats_flag_and_conflict_flags():
    res = normalize_statement_entries(_ext([
        # column says deposit, flag says DR — column wins, conflict recorded
        {"raw_amount": "70.00", "col_direction": "income", "flag": "DR",
         "merchant": "SAMPLE NAME"},
    ]))
    (e,) = res.entries
    assert e.type == "income"
    assert e.dir_conflict


def test_direction_balance_delta_is_top_priority():
    # savings chain: 100.00 → 220.00 (rose) but flag says DR
    res = normalize_statement_entries(_ext([
        {"raw_amount": "100.00", "balance_after": "100.00", "merchant": "SEED"},
        {"raw_amount": "120.00", "flag": "DR", "balance_after": "220.00",
         "merchant": "X"},
    ]))
    e = res.entries[1]
    assert e.type == "income"          # balance rose on savings = money in
    assert e.dir_conflict
    assert not e.balance_mismatch      # delta consistent with income


def test_direction_balance_delta_on_credit_card_polarity():
    # card: balance rising = new debt = expense, even for an unsigned row
    res = normalize_statement_entries(_ext([
        {"raw_amount": "6,618.44", "balance_after": "6,618.44", "merchant": "PREV"},
        {"raw_amount": "128.00", "balance_after": "6,746.44", "merchant": "WECHAT"},
    ], doc_type="credit_card_statement"))
    assert res.entries[1].type == "expense"
    assert not res.entries[1].dir_conflict


def test_balance_mismatch_flags_only_the_bad_row():
    res = normalize_statement_entries(_ext([
        {"raw_amount": "-100.00", "balance_after": "900.00", "merchant": "A"},
        {"raw_amount": "-50.00", "balance_after": "850.00", "merchant": "B"},
        {"raw_amount": "-30.00", "balance_after": "810.00", "merchant": "C"},  # should be 820
        {"raw_amount": "-10.00", "balance_after": "800.00", "merchant": "D"},
    ]))
    flags = [e.balance_mismatch for e in res.entries]
    # chains re-anchor on each row's STATED balance: one misread flags one
    # row, the next row validates against the stated balance and passes
    assert flags == [False, False, True, False]


def test_excluded_repayment_keeps_balance_chain_intact():
    # repayment row excluded from matching must still advance the balance
    # chain — otherwise the following row false-flags balance_mismatch
    res = normalize_statement_entries(_ext([
        {"raw_amount": "1000.00", "col_direction": "income", "balance_after": "1000.00",
         "merchant": "SEED"},
        {"raw_amount": "1571.90", "kind": "repayment", "col_direction": "expense",
         "balance_after": "-571.90", "merchant": "CC PAYMENT"},
        {"raw_amount": "-70.00", "balance_after": "-641.90", "merchant": "AFTER"},
    ]))
    assert [e.kind for e in res.excluded] == ["repayment"]
    after = res.entries[-1]
    assert not after.balance_mismatch
    assert after.type == "expense" and not after.dir_conflict


def test_overdraft_chain_keeps_direction():
    # balances stay negative throughout: -550 → -620 → DR-suffixed -690 —
    # signed balances must read all as money OUT (abs() parsing flipped directions)
    res = normalize_statement_entries(_ext([
        {"raw_amount": "-50.00", "balance_after": "-550.00", "merchant": "A"},
        {"raw_amount": "-70.00", "balance_after": "-620.00", "merchant": "B"},
        {"raw_amount": "-70.00", "balance_after": "-690.00DR", "merchant": "C"},
    ]))
    b, c = res.entries[1], res.entries[2]
    assert b.type == "expense" and not b.dir_conflict and not b.balance_mismatch
    assert c.type == "expense" and not c.balance_mismatch   # DR suffix = negative
    assert not c.dir_conflict


def test_cross_zero_balance_chain():
    # +50 → -20 on a 70 withdrawal crosses zero without breaking the chain
    res = normalize_statement_entries(_ext([
        {"raw_amount": "-50.00", "balance_after": "50.00", "merchant": "A"},
        {"raw_amount": "-70.00", "balance_after": "-20.00", "merchant": "B"},
    ]))
    b = res.entries[1]
    assert b.type == "expense"
    assert not b.balance_mismatch and not b.dir_conflict


def test_stuck_balance_flags_mismatch():
    # balance misread as the previous value (delta 0, amount > 0) must flag —
    # the `if delta` guard skipped the check exactly when the balance stuck
    res = normalize_statement_entries(_ext([
        {"raw_amount": "-50.00", "balance_after": "500.00", "merchant": "A"},
        {"raw_amount": "-30.00", "balance_after": "500.00", "merchant": "B"},
    ]))
    assert res.entries[1].balance_mismatch


def test_garbage_date_is_not_silently_inherited():
    # a present-but-unparseable date cell must flag, not borrow the row above
    res = normalize_statement_entries(_ext([
        {"trade_date": "17 Sep", "raw_amount": "-10.00", "merchant": "A"},
        {"trade_date": "31 Stam", "raw_amount": "-20.00", "merchant": "B"},
    ]))
    b = res.entries[1]
    assert b.date_unparsed
    assert b.date is None


# ── dates & currency ────────────────────────────────────────────────────────

def test_dual_dates_use_trade_and_note_post():
    res = normalize_statement_entries(_ext([
        {"trade_date": "14 AUG 2026", "post_date": "17 AUG 2026",
         "raw_amount": "345.20", "merchant": "GENKI SUSHI"},
    ]))
    (e,) = res.entries
    assert e.date.isoformat() == "2026-08-14"
    assert e.post_date.isoformat() == "2026-08-17"
    assert "入账 2026-08-17" in e.notes


def test_post_only_entry_uses_post_date():
    res = normalize_statement_entries(_ext([
        {"post_date": "2026-09-04", "raw_amount": "500.00", "merchant": "OCTOPUS"},
    ]))
    (e,) = res.entries
    assert e.date.isoformat() == "2026-09-04"


def test_date_inheritance_from_row_above():
    res = normalize_statement_entries(_ext([
        {"trade_date": "17 Sep", "raw_amount": "-10,000.00", "merchant": "CHEQUE"},
        {"raw_amount": "-15,661.71", "merchant": "WECHAT PAY HK"},  # no date cell
    ]))
    assert res.entries[1].date.isoformat() == "2026-09-17"
    assert not res.entries[1].date_unparsed


def test_first_row_without_any_date_is_flagged():
    res = normalize_statement_entries(_ext([
        {"raw_amount": "-100.00", "merchant": "NO DATE"},
    ]))
    assert res.entries[0].date_unparsed


def test_multicurrency_entries_and_separate_balance_chains():
    res = normalize_statement_entries(_ext([
        {"raw_amount": "-2,000.00", "currency": "HKD", "balance_after": "401,005.73",
         "merchant": "FUND"},
        {"raw_amount": "40,232", "currency": "JPY", "balance_after": "62,505",
         "merchant": "DEPOSIT"},
        {"raw_amount": "-800.00", "currency": "HKD", "balance_after": "400,205.73",
         "merchant": "AFTER"},
    ]))
    currencies = [e.currency for e in res.entries]
    assert currencies == ["HKD", "JPY", "HKD"]
    assert [e.amount for e in res.entries] == [
        Decimal("2000.00"), Decimal("40232"), Decimal("800.00"),
    ]
    assert not any(e.balance_mismatch for e in res.entries)


def test_currency_missing_flagged():
    res = normalize_statement_entries({
        "doc_type": "bank_statement",
        "statement_meta": {"period_start": "2026-09-01", "period_end": "2026-09-30"},
        "entries": [{"raw_amount": "-100.00", "merchant": "X"}],
    })
    assert res.entries[0].currency_missing
    assert res.entries[0].currency is None


# ── kind filter, period, caps ───────────────────────────────────────────────

def test_kind_filter_splits_excluded():
    res = normalize_statement_entries(_ext([
        {"raw_amount": "-128.00", "kind": "purchase", "merchant": "W"},
        {"raw_amount": "6,618.44CR", "kind": "repayment", "merchant": "AUTOPAY"},
        {"raw_amount": "0.01", "kind": "interest", "merchant": "INT"},
        {"raw_amount": "30.00", "kind": "fee", "merchant": "FEE"},
        {"raw_amount": "-60.00", "kind": "other", "merchant": "O"},
    ]))
    assert [e.kind for e in res.entries] == ["purchase", "other"]
    assert [e.kind for e in res.excluded] == ["repayment", "interest", "fee"]


def test_period_derived_from_entries_when_meta_lacks_it():
    res = normalize_statement_entries({
        "doc_type": "bank_statement",
        "statement_meta": {"currency": "HKD"},
        "entries": [
            {"trade_date": "2026-09-05", "raw_amount": "-10.00", "merchant": "A"},
            {"trade_date": "2026-09-25", "raw_amount": "-20.00", "merchant": "B"},
        ],
    })
    assert res.period_derived
    assert res.period_start.isoformat() == "2026-09-05"
    assert res.period_end.isoformat() == "2026-09-25"


def test_entry_cap_truncates():
    entries = [
        {"trade_date": f"2026-09-{d:02d}", "raw_amount": "-1.00", "merchant": "X"}
        for d in range(1, 6)
    ]
    res = normalize_statement_entries(_ext(entries), max_entries=3)
    assert len(res.entries) == 3
    assert res.truncated_entries


def test_entry_cap_invalid_raises():
    with pytest.raises(ValueError, match="max_entries"):
        normalize_statement_entries(_ext([]), max_entries=0)


def test_out_of_period_entry_flagged():
    res = normalize_statement_entries(_ext([
        {"trade_date": "2026-07-15", "raw_amount": "-10.00", "merchant": "OLD"},
        {"trade_date": "2026-09-10", "raw_amount": "-20.00", "merchant": "IN"},
    ]))
    assert res.entries[0].out_of_period
    assert not res.entries[1].out_of_period
