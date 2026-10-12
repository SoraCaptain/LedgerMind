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
        {"raw_amount": "-2,000.00", "currency": "HKD", "balance_after": "401,000.00",
         "merchant": "FUND"},
        {"raw_amount": "40,232", "currency": "JPY", "balance_after": "62,505",
         "merchant": "DEPOSIT"},
        {"raw_amount": "-800.00", "currency": "HKD", "balance_after": "400,200.00",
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


# ═════════════════════ match_statement (step 2b) ════════════════════════════

from datetime import datetime  # noqa: E402

from app.models.account import Account, AccountType  # noqa: E402
from app.models.transaction import Transaction  # noqa: E402
from app.services.reconciliation import match_statement  # noqa: E402

UID = 1  # seeded test user


def _mk_account(db, name, currency="HKD", atype=AccountType.credit_card):
    acc = Account(user_id=UID, name=name, type=atype, default_currency=currency)
    db.add(acc)
    db.flush()
    return acc.id


def _mk_txn(db, account_id, *, type="expense", amount="128.00", currency="HKD",
            date="2026-09-28", merchant="", title=""):
    tx = Transaction(
        user_id=UID, ledger_id=1, account_id=account_id, type=type,
        original_amount=Decimal(amount), currency=currency,
        base_amount=Decimal(amount), base_currency=currency,
        txn_date=datetime.fromisoformat(date), merchant=merchant, title=title,
    )
    db.add(tx)
    db.flush()
    return tx.id


def _stmt(entries, doc_type="credit_card_statement"):
    return normalize_statement_entries(_ext(entries, doc_type=doc_type))


def test_exact_match_with_two_day_buffer(db):
    acc = _mk_account(db, "Red")
    t_same = _mk_txn(db, acc, amount="128.00", date="2026-09-28")
    t_edge = _mk_txn(db, acc, amount="49.25", date="2026-09-26")
    t_far = _mk_txn(db, acc, amount="29.32", date="2026-09-25")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-28", "raw_amount": "128.00", "merchant": "W"},
        {"trade_date": "2026-09-28", "raw_amount": "49.25", "merchant": "W"},
        {"trade_date": "2026-09-28", "raw_amount": "29.32", "merchant": "W"},
    ]), stmt_account_ids={acc})

    matched_ids = {p.txn.id for p in res.matched}
    assert matched_ids == {t_same, t_edge}      # 2d in, 3d out
    assert [e.amount for e in res.missing] == [Decimal("29.32")]


def test_post_only_entry_uses_wide_window(db):
    acc = _mk_account(db, "Red")
    t5 = _mk_txn(db, acc, amount="500.00", date="2026-10-03")
    _mk_txn(db, acc, amount="91.60", date="2026-10-04")

    res = match_statement(db, UID, _stmt([
        {"post_date": "2026-09-28", "raw_amount": "500.00", "merchant": "O"},
        {"post_date": "2026-09-28", "raw_amount": "91.60", "merchant": "O"},
    ]), stmt_account_ids={acc})

    assert {p.txn.id for p in res.matched} == {t5}   # 5d lag matches
    assert len(res.missing) == 1                      # 6d lag does not


def test_same_amount_greedy_one_to_one(db):
    acc = _mk_account(db, "Red")
    t_a = _mk_txn(db, acc, amount="5.37", date="2026-09-10", merchant="macaubus")
    t_b = _mk_txn(db, acc, amount="5.37", date="2026-09-12", merchant="macaubus")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-10", "raw_amount": "5.37", "merchant": "AlipayHK*macaubus"},
        {"trade_date": "2026-09-12", "raw_amount": "5.37", "merchant": "AlipayHK*macaubus"},
    ]), stmt_account_ids={acc})

    assert {p.txn.id for p in res.matched} == {t_a, t_b}
    assert not res.missing


def test_direction_mismatch(db):
    acc = _mk_account(db, "Red")
    t = _mk_txn(db, acc, type="expense", amount="500.00", date="2026-09-15")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-15", "raw_amount": "500.00", "col_direction": "income",
         "merchant": "REFUND"},
    ]), stmt_account_ids={acc})

    (m,) = res.mismatches
    assert m.kind == "direction"
    assert m.txn.id == t
    assert m.fix == {"type": "income"}


def test_currency_mismatch(db):
    acc = _mk_account(db, "Red")
    t = _mk_txn(db, acc, amount="128.00", currency="CNY", date="2026-09-28")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-28", "raw_amount": "128.00", "currency": "HKD",
         "merchant": "W"},
    ]), stmt_account_ids={acc})

    (m,) = res.mismatches
    assert m.kind == "currency"
    assert m.fix == {"currency": "HKD"}


def test_amount_mismatch_needs_merchant_evidence(db):
    acc = _mk_account(db, "Red")
    _mk_txn(db, acc, amount="182.00", date="2026-09-28", merchant="WECHAT PAY HK")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-28", "raw_amount": "128.00", "merchant": "WeChat Pay Hong Kong"},
        {"trade_date": "2026-09-28", "raw_amount": "99.00", "merchant": "MTR"},
    ]), stmt_account_ids={acc})

    (m,) = res.mismatches
    assert m.kind == "amount"
    assert m.fix == {"original_amount": Decimal("128.00")}
    # no merchant overlap → no amount pairing, falls to missing
    assert [e.amount for e in res.missing] == [Decimal("99.00")]


def test_date_mismatch_requires_unique_candidate(db):
    acc = _mk_account(db, "Red")
    _mk_txn(db, acc, amount="250.00", date="2026-09-10", merchant="OCTOPUS CARDS LTD")
    _mk_txn(db, acc, amount="250.00", date="2026-09-20", merchant="OCTOPUS CARDS LTD")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-28", "raw_amount": "250.00", "merchant": "OCTOPUS CARDS LTD"},
    ]), stmt_account_ids={acc})

    # two same-amount candidates outside the window (recurring top-ups) →
    # no date-correction suggestion, stays missing
    assert not res.mismatches
    assert len(res.missing) == 1


def test_date_mismatch_unique(db):
    acc = _mk_account(db, "Red")
    t = _mk_txn(db, acc, amount="250.00", date="2026-09-10", merchant="OCTOPUS CARDS LTD")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-28", "raw_amount": "250.00", "merchant": "Octopus Cards Ltd"},
    ]), stmt_account_ids={acc})

    (m,) = res.mismatches
    assert m.kind == "date"
    assert m.txn.id == t
    assert m.fix["txn_date"] == datetime(2026, 9, 28, 0, 0)


def test_duplicate_detection(db):
    acc = _mk_account(db, "Red")
    _mk_txn(db, acc, amount="250.00", date="2026-09-28", merchant="OCTOPUS CARDS LTD")
    t_dup = _mk_txn(db, acc, amount="250.00", date="2026-09-28", merchant="OCTOPUS CARDS LTD")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-28", "raw_amount": "250.00", "merchant": "OCTOPUS CARDS LTD"},
    ]), stmt_account_ids={acc})

    (m,) = res.mismatches
    assert m.kind == "duplicate"
    assert m.fix == {"delete": t_dup}


def test_account_mismatch_demotion(db):
    card = _mk_account(db, "Red")
    wechat = _mk_account(db, "微信", atype=AccountType.wechat)
    t_wrong = _mk_txn(db, wechat, amount="38.00", date="2026-09-28", title="西瓜")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-28", "raw_amount": "38.00", "merchant": "WECHAT PAY"},
    ]), stmt_account_ids={card})

    (m,) = res.mismatches
    assert m.kind == "account"
    assert m.txn.id == t_wrong
    assert m.fix == {"account_move": True}   # target resolved per-currency at execution
    assert not res.matched


def test_reverse_diff_scoping_and_labels(db):
    card = _mk_account(db, "Red")
    other = _mk_account(db, "现金", atype=AccountType.cash)
    _mk_txn(db, card, amount="10.00", date="2026-09-10")                 # plain
    _mk_txn(db, card, amount="20.00", date="2026-09-27")                 # tail → next_statement
    _mk_txn(db, card, amount="30.00", date="2026-08-28")                 # before period → boundary
    _mk_txn(db, card, amount="40.00", date="2026-10-01")                 # after period → dropped
    _mk_txn(db, other, amount="50.00", date="2026-09-10")                # other account → dropped
    db.add(Transaction(
        user_id=UID, ledger_id=1, account_id=card, type="transfer",
        original_amount=Decimal("60.00"), currency="HKD",
        base_amount=Decimal("60.00"), base_currency="HKD",
        txn_date=datetime.fromisoformat("2026-09-10"),
    ))                                                                    # transfer → dropped

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-28", "raw_amount": "128.00", "merchant": "W"},
    ]), stmt_account_ids={card}, reverse_diff_account_ids={card})

    labels = {t.amount: label for t, label in res.reverse_diff}
    assert labels == {
        Decimal("10.00"): "unmatched",
        Decimal("20.00"): "next_statement",
        Decimal("30.00"): "boundary",
    }


def test_reverse_diff_opt_out_for_channel_bills(db):
    """The ledger-import caller shape: stmt_account_ids set (demotion on)
    but no reverse_diff_account_ids — a channel bill doesn't cover non-channel
    card usage, so recorded-but-not-on-bill must not surface."""
    card = _mk_account(db, "Red")
    _mk_txn(db, card, amount="10.00", date="2026-09-10")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-28", "raw_amount": "128.00", "merchant": "W"},
    ]), stmt_account_ids={card})

    assert res.reverse_diff == []


def test_suspect_entry_goes_uncertain_not_matched(db):
    acc = _mk_account(db, "Red")
    _mk_txn(db, acc, amount="70.00", date="2026-09-08")

    res = match_statement(db, UID, _stmt([
        # column says deposit, flag says DR → dir_conflict
        {"trade_date": "2026-09-08", "raw_amount": "70.00",
         "col_direction": "income", "flag": "DR", "merchant": "X"},
    ]), stmt_account_ids={acc})

    assert not res.matched
    reason = res.uncertain[0][1]
    assert reason == "方向信号冲突"


def test_enrichment_candidates(db):
    acc = _mk_account(db, "Red")
    _mk_txn(db, acc, amount="11.73", date="2026-09-11", merchant="", title="便利店")
    _mk_txn(db, acc, amount="26.97", date="2026-09-11", merchant="7-11", title="")
    _mk_txn(db, acc, amount="91.60", date="2026-09-18", merchant="SEVEN", title="")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-11", "raw_amount": "11.73", "merchant": "7-ELEVEN, HK"},
        {"trade_date": "2026-09-11", "raw_amount": "26.97", "merchant": "7-ELEVEN, HK"},
        {"trade_date": "2026-09-18", "raw_amount": "91.60", "merchant": ""},
    ]), stmt_account_ids={acc})

    modes = {(c.txn.amount, c.mode) for c in res.enrichment}
    assert modes == {(Decimal("11.73"), "fill"), (Decimal("26.97"), "note")}


def test_no_period_marks_everything_uncertain(db):
    res = match_statement(None, UID, normalize_statement_entries({
        "doc_type": "bank_statement",
        "statement_meta": {},
        "entries": [{"raw_amount": "-10.00", "merchant": "X"}],
    }))

    assert res.uncertain[0][1] == "账期未知，无法圈定查询窗口"
    assert not res.matched and not res.missing


def test_no_double_reporting_in_reverse_diff(db):
    card = _mk_account(db, "Red")
    # consumed via a direction mismatch...
    t_dir = _mk_txn(db, card, type="expense", amount="99.10", currency="HKD",
                    date="2026-09-15")
    # ...and merely referenced by a near-currency uncertain pairing
    t_near = _mk_txn(db, card, amount="99.10", currency="CNY", date="2026-09-15")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-15", "raw_amount": "99.10", "col_direction": "income",
         "merchant": "R"},
        {"trade_date": "2026-09-15", "raw_amount": "99.00", "merchant": "S"},
    ]), stmt_account_ids={card}, reverse_diff_account_ids={card})

    assert [m.kind for m in res.mismatches] == ["direction"]
    assert any("近似金额" in reason for _, reason in res.uncertain)
    reverse_ids = {t.id for t, _ in res.reverse_diff}
    assert t_dir not in reverse_ids and t_near not in reverse_ids


def test_post_only_entry_with_lagged_same_amount_is_uncertain(db):
    card = _mk_account(db, "Red")
    _mk_txn(db, card, amount="250.00", date="2026-09-20", merchant="OCTOPUS CARDS LTD")

    res = match_statement(db, UID, _stmt([
        {"post_date": "2026-09-28", "raw_amount": "250.00",
         "merchant": "OCTOPUS CARDS LTD"},
    ]), stmt_account_ids={card})

    # 8d beyond the wide window, same amount inside the period — posting lag
    # beyond expectation vs a real miss is ambiguous: uncertain, no suggestion
    assert not res.matched and not res.mismatches and not res.missing
    assert "滞后或漏记待确认" in res.uncertain[0][1]
    assert not res.reverse_diff   # the cited txn must not double-report


def test_direction_kind_requires_exact_amount(db):
    card = _mk_account(db, "Red")
    _mk_txn(db, card, type="expense", amount="499.00", date="2026-09-15")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-15", "raw_amount": "500.00", "col_direction": "income",
         "merchant": "R"},
    ]), stmt_account_ids={card})

    assert not res.mismatches           # near-equal opposite-type ≠ direction kind
    assert len(res.missing) == 1


def test_duplicate_kind_requires_merchant_similarity(db):
    card = _mk_account(db, "Red")
    _mk_txn(db, card, amount="250.00", date="2026-09-28", merchant="OCTOPUS CARDS LTD")
    _mk_txn(db, card, amount="250.00", date="2026-09-28", merchant="STARBUCKS HK")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-28", "raw_amount": "250.00", "merchant": "OCTOPUS CARDS LTD"},
    ]), stmt_account_ids={card}, reverse_diff_account_ids={card})

    assert not res.mismatches           # leftover same-amount but alien merchant stays
    reverse_ids = {t.id for t, _ in res.reverse_diff}
    assert len(reverse_ids) == 1        # only the starbucks row is unaccounted for


def test_same_account_match_is_not_demoted(db):
    card = _mk_account(db, "Red")
    _mk_txn(db, card, amount="38.00", date="2026-09-28", title="西瓜")

    res = match_statement(db, UID, _stmt([
        {"trade_date": "2026-09-28", "raw_amount": "38.00", "merchant": "WECHAT PAY"},
    ]), stmt_account_ids={card})

    assert len(res.matched) == 1 and not res.mismatches


# ── opening-balance anchor + sparse-group validation (anti-merge) ───────────

def test_opening_balance_anchors_first_row():
    # merged 24-Aug group: ONE 2,000 entry carrying the group's printed
    # balance — with the B/F anchor the 4,000 delta mismatch fires
    res = normalize_statement_entries({
        "doc_type": "bank_statement",
        "statement_meta": {"period_start": "2026-08-17", "period_end": "2026-09-17",
                           "currency": "HKD",
                           "opening_balances": {"HKD": "405000.00"}},
        "entries": [
            {"trade_date": "24 Aug 2026", "raw_amount": "2,000.00",
             "col_direction": "expense", "currency": "HKD",
             "merchant": "MERGED FUND+FX", "balance_after": "401,000.00"},
        ],
    })
    assert res.entries[0].balance_mismatch       # 405000.00-2000 ≠ 401000.00


def test_sparse_group_spans_two_rows_cleanly():
    # the correct split: fund row prints amount only, fx row prints the
    # group's balance — carried amounts make the delta check pass
    res = normalize_statement_entries({
        "doc_type": "bank_statement",
        "statement_meta": {"period_start": "2026-08-17", "period_end": "2026-09-17",
                           "currency": "HKD",
                           "opening_balances": {"HKD": "405000.00"}},
        "entries": [
            {"trade_date": "24 Aug 2026", "raw_amount": "2,000.00",
             "col_direction": "expense", "currency": "HKD",
             "merchant": "FUND", "balance_after": None},
            {"trade_date": "24 Aug 2026", "raw_amount": "2,000.00",
             "col_direction": "expense", "currency": "HKD",
             "merchant": "FX LEG", "balance_after": "401,000.00"},
        ],
    })
    assert not any(e.balance_mismatch for e in res.entries)
    assert all(e.type == "expense" for e in res.entries)


def test_group_direction_from_solo_balance_only():
    # a group's second row must NOT borrow the group-sum delta as its own
    # direction signal (col_direction still applies)
    res = normalize_statement_entries({
        "doc_type": "bank_statement",
        "statement_meta": {"period_start": "2026-08-17", "period_end": "2026-09-17"},
        "entries": [
            {"trade_date": "24 Aug 2026", "raw_amount": "70.00",
             "col_direction": "income", "currency": "HKD", "merchant": "A",
             "balance_after": None},
            {"trade_date": "24 Aug 2026", "raw_amount": "50.00",
             "col_direction": "income", "currency": "HKD", "merchant": "B",
             "balance_after": "120.00"},
        ],
    })
    assert [e.type for e in res.entries] == ["income", "income"]
    assert not any(e.dir_conflict for e in res.entries)


def test_entry_label_notes_fallback():
    from app.services.reconciliation import (
    StmtEntry,
    entry_label,
    strip_post_date_note,
)

    def _e(merchant="", notes=""):
        return StmtEntry(type="expense", amount=Decimal("10"), currency="HKD",
                         trade_date=None, post_date=None, merchant=merchant,
                         notes=notes, kind="purchase")

    assert entry_label(_e(merchant="AMZN"), "(无)") == "AMZN"
    assert entry_label(_e(notes="JR 东日本周游券"), "(无)") == "JR 东日本周游券"
    assert entry_label(_e(merchant="招行", notes="差额"), "(无)") == "招行〔差额〕"
    assert entry_label(_e(), "(无)") == "(无)"
    assert len(entry_label(_e(notes="长" * 80), "(无)")) == 40   # display cap
    # synthetic post-date suffix is provenance, not label material
    assert entry_label(_e(merchant="AMZN", notes="入账 2026-10-01"), "(无)") == "AMZN"
    assert entry_label(_e(notes="JR pass 入账 2026-10-01"), "(无)") == "JR pass"
    assert strip_post_date_note("入账 2026-10-01") == ""
