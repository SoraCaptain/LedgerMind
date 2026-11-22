"""Schema invariants for eval_classifier CASES — guards future case additions.

No network, no LLM: pure structure checks so a malformed/undercovering case
set fails fast in unit tests instead of silently skewing eval baselines.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from eval_classifier import CASES  # noqa: E402

ALL_INTENTS = {
    "record_transaction", "query_transactions", "report_summary", "create_account",
    "manage_categories", "add_currency", "exchange_rate_query", "switch_ledger",
    "help", "report_period", "budget_set", "budget_advice", "budget_status",
    "update_or_delete_transaction", "parse_receipt", "create_ledger",
    "adjust_balance", "update_account", "update_ledger", "delete_ledger",
    "query_ledger_currency", "query_accounts", "delete_account", "analysis",
    "parse_statement", "scheduled_txn",
}


def test_ids_unique():
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids)), "duplicate case ids"


def test_cases_wellformed():
    for c in CASES:
        assert (c.get("text") or "").strip() or c.get("state"), f"{c['id']}: no text and no state"
        assert c["intent"] in ALL_INTENTS, f"{c['id']}: unknown intent {c['intent']!r}"
        for fpath, check in c["fields"]:
            assert isinstance(fpath, str) and fpath, f"{c['id']}: bad field path {fpath!r}"
            assert callable(check), f"{c['id']}: checker for {fpath} not callable"
        assert isinstance(c.get("det", False), bool)


def test_every_intent_covered_at_least_twice():
    counts: dict[str, int] = {}
    for c in CASES:
        counts[c["intent"]] = counts.get(c["intent"], 0) + 1
    missing = {i: n for i, n in counts.items() if n < 2}
    assert not missing, f"under-covered intents: {missing}"
    uncovered = ALL_INTENTS - set(counts)
    assert not uncovered, f"intents with zero cases: {sorted(uncovered)}"


def test_case_count_floor():
    # The P0 baseline was built at ~80 cases; shrinking the set invalidates
    # accuracy comparisons against stored baselines.
    assert len(CASES) >= 75, f"only {len(CASES)} cases"
