"""Intent → node routing — single source of truth for graph assembly.

NODE_SPECS drives both route_by_intent() and build_ledger_graph(): adding a new
node means adding one entry here. Previously the routing dict, the add_node
calls, and the conditional-edges mapping (three places) had to stay in sync.
"""

from dataclasses import dataclass
from typing import Any, Callable

from app.agent.graphs.nodes.accounts import (
    create_account_node,
    delete_account_node,
    merge_accounts_node,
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
from app.agent.state import LedgerGraphState


@dataclass(frozen=True)
class NodeSpec:
    """One handler node and the intents routed to it."""

    name: str                                   # graph node id
    handler: Callable[[LedgerGraphState], Any]  # async (state) -> partial state
    intents: tuple[str, ...] = ()               # intents routed here


NODE_SPECS: tuple[NodeSpec, ...] = (
    NodeSpec("record_transaction", record_transaction_node, ("record_transaction",)),
    NodeSpec("query_transactions", query_transactions_node, ("query_transactions",)),
    NodeSpec("report_summary", report_summary_node, ("report_summary",)),
    NodeSpec("report_period", report_period_node, ("report_period",)),
    NodeSpec("budget_node", budget_node, ("budget_set", "budget_advice", "budget_status")),
    NodeSpec("update_or_delete", update_or_delete_node, ("update_or_delete_transaction",)),
    NodeSpec("analyst", analyst_node, ("analysis",)),
    NodeSpec("parse_receipt", parse_receipt_node, ("parse_receipt",)),
    NodeSpec("parse_statement", parse_statement_node, ("parse_statement",)),
    NodeSpec("scheduled_txn", scheduled_txn_node, ("scheduled_txn",)),
    NodeSpec("create_ledger", create_ledger_node, ("create_ledger",)),
    NodeSpec("update_ledger", update_ledger_node, ("update_ledger",)),
    NodeSpec("delete_ledger", delete_ledger_node, ("delete_ledger",)),
    NodeSpec("create_account", create_account_node, ("create_account",)),
    NodeSpec("update_account", update_account_node, ("update_account",)),
    NodeSpec("delete_account", delete_account_node, ("delete_account",)),
    NodeSpec("merge_accounts", merge_accounts_node, ("merge_accounts",)),
    # Grab-bag node for single-tool intents + the help fallback.
    NodeSpec(
        "tool_node",
        tool_node,
        ("adjust_balance", "manage_categories", "add_currency",
         "exchange_rate_query", "switch_ledger", "query_ledger_currency",
         "query_accounts", "help"),
    ),
)

INTENT_TO_NODE: dict[str, str] = {
    intent: spec.name for spec in NODE_SPECS for intent in spec.intents
}
DEFAULT_NODE = "tool_node"


def route_by_intent(state: LedgerGraphState) -> str:
    intent = state.get("intent", "help")
    return INTENT_TO_NODE.get(intent, DEFAULT_NODE)
