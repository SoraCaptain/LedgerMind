"""LedgerMind Agent Graph — facade over the decoupled modules (manual HITL,
compatible with langgraph 0.1.5).

This module keeps the assembly entry point (build_ledger_graph) and re-exports
every symbol the runtime and tests import from this path. Implementation lives in:

  classifier.py  — intent classification prompt + node
  nodes/         — handler nodes grouped by domain
  resolvers.py   — per-user entity resolution (account/category/ledger)
  routing.py     — NODE_SPECS: single source of truth for intent → node
  utils.py       — pure helpers (JSON parsing, currency aliases)
  prompts.py     — LLM prompt templates

NOTE: get_text_llm is deliberately NOT re-exported — tests must patch it at its
consumer module (classifier / nodes.receipts) so a stale patch fails loudly.
"""

from langgraph.graph import END, StateGraph

from app.agent.graphs.classifier import INTENT_PROMPT, intent_classifier_node
from app.agent.graphs.nodes.accounts import (
    create_account_node,
    tool_node,
    update_account_node,
)
from app.agent.graphs.nodes.analyst import analyst_node
from app.agent.graphs.nodes.ledgers import (
    create_ledger_node,
    delete_ledger_node,
    update_ledger_node,
)
from app.agent.graphs.nodes.receipts import parse_receipt_node
from app.agent.graphs.nodes.scheduled import scheduled_txn_node
from app.agent.graphs.nodes.statements import parse_statement_node
from app.agent.graphs.nodes.reports import (
    budget_node,
    report_period_node,
    report_summary_node,
)
from app.agent.graphs.nodes.transactions import (
    query_transactions_node,
    record_transaction_node,
    update_or_delete_node,
)
from app.agent.graphs.resolvers import (
    _account_clarify_text,
    _build_entity_context,
    _resolve_account,
    _resolve_category,
    _resolve_ledger,
    _suggest_entities,
)
from app.agent.graphs.routing import NODE_SPECS, route_by_intent
from app.agent.graphs.utils import (
    _CURRENCY_ALIASES,
    _normalize_account_currency,
    _safe_json,
)
from app.agent.state import LedgerGraphState

__all__ = [
    "build_ledger_graph",
    "INTENT_PROMPT",
    "intent_classifier_node",
    "analyst_node",
    "record_transaction_node",
    "query_transactions_node",
    "update_or_delete_node",
    "parse_receipt_node",
    "parse_statement_node",
    "scheduled_txn_node",
    "report_summary_node",
    "report_period_node",
    "budget_node",
    "create_ledger_node",
    "update_ledger_node",
    "delete_ledger_node",
    "create_account_node",
    "update_account_node",
    "tool_node",
    "route_by_intent",
    "NODE_SPECS",
    "_safe_json",
    "_normalize_account_currency",
    "_CURRENCY_ALIASES",
    "_build_entity_context",
    "_resolve_account",
    "_resolve_category",
    "_resolve_ledger",
    "_account_clarify_text",
    "_suggest_entities",
]

ENTRY_NODE = "intent_classifier"


async def build_ledger_graph():
    """Assemble the graph from the NODE_SPECS routing table."""
    graph = StateGraph(LedgerGraphState)

    graph.add_node(ENTRY_NODE, intent_classifier_node)
    for spec in NODE_SPECS:
        graph.add_node(spec.name, spec.handler)

    graph.set_entry_point(ENTRY_NODE)
    graph.add_conditional_edges(
        ENTRY_NODE, route_by_intent, {spec.name: spec.name for spec in NODE_SPECS}
    )
    for spec in NODE_SPECS:
        graph.add_edge(spec.name, END)

    return graph.compile()
