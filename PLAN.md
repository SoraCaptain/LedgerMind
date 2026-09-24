# Refactor: decouple `backend/app/agent/graphs/ledger_graph.py` (1266 lines)

## Goal

Split the monolithic graph file into per-domain modules with a facade, zero behavior
change. All existing importers (`runtime.py` + 8 test files) keep working via re-exports.

## Target structure

```
app/agent/graphs/
├── ledger_graph.py        # facade: build_ledger_graph + re-exports (~60 lines)
├── utils.py               # _safe_json, _CURRENCY_ALIASES, _normalize_account_currency
├── resolvers.py           # _build_entity_context, _resolve_account, _account_clarify_text,
│                          # _resolve_category, _resolve_ledger (DB-backed entity resolution)
├── classifier.py          # INTENT_PROMPT + intent_classifier_node
├── prompts.py             # receipt EXTRACTION_PROMPT (currently embedded in parse_receipt_node)
├── routing.py             # NODE_SPECS table + route_by_intent (single source of truth)
└── nodes/
    ├── __init__.py
    ├── transactions.py    # record / query / update_or_delete
    ├── receipts.py        # parse_receipt_node + _build_receipt_clarify
    ├── reports.py         # report_summary / report_period / budget
    ├── ledgers.py         # create_ledger / update_ledger
    └── accounts.py        # create_account / update_account + tool_node (misc intents)
```

## Key decisions

1. **Facade**: `ledger_graph.py` re-exports every symbol tests/runtime import:
   `build_ledger_graph, route_by_intent, intent_classifier_node, INTENT_PROMPT,
   record_transaction_node, parse_receipt_node, budget_node, tool_node,
   create_ledger_node, create_account_node, update_account_node, update_ledger_node,
   query_transactions_node, report_summary_node, report_period_node, update_or_delete_node,
   _safe_json, _build_entity_context, _build_receipt_clarify, _resolve_account,
   _resolve_category, _resolve_ledger, _account_clarify_text, _normalize_account_currency, _CURRENCY_ALIASES`
2. **Routing single source of truth**: `NODE_SPECS` (name, handler, intents) in routing.py;
   route_by_intent + graph builder both derive from it (today 3 places must stay in sync).
3. **Node signatures unchanged**: `async def x(state: LedgerGraphState) -> dict`.
4. **Lazy imports hoisted** to module level — verified tools/memory/models do NOT import graphs.
5. **Drop debug print** in intent_classifier_node.

## Phases (pytest green after each)

1. utils.py + resolvers.py
2. classifier.py + prompts.py
3. nodes/ domain modules (one commit-sized step, verify)
4. routing.py + ledger_graph.py facade
5. Full pytest + graph compile smoke test
