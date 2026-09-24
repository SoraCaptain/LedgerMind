# TODO — ledger_graph.py decoupling

- [x] Phase 1: extract utils.py + resolvers.py (pytest = baseline: 7 pre-existing failures in test_transactions.py, 131 passed)
- [x] Phase 2: extract classifier.py + prompts.py (fixed _patch_llm target in test_agent.py; pytest = baseline)
- [x] Phase 3: extract nodes/ (fixed _patch_receipt_llm target in test_transfer_and_receipt.py; pytest = baseline)
- [x] Phase 4: routing.py NODE_SPECS + ledger_graph.py facade (fixed get_text_llm patch target in 4 more test files)
- [x] Phase 5: full pytest (131 passed = baseline, 7 pre-existing network failures) + graph compile (15 nodes) + app import + body-level diff verification (19/23 identical, 4 intentional changes)
Done. ledger_graph.py: 1266 → 100 lines (facade). Behavior unchanged.
