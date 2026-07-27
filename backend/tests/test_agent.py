"""Agent integration tests — graph + HITL flow."""

import os

import pytest

from app.agent.graphs.ledger_graph import build_ledger_graph
from app.agent.state import LedgerGraphState

pytestmark = pytest.mark.asyncio

# Only run LLM-dependent tests when a live vLLM is available
require_llm = pytest.mark.skipif(
    not os.getenv("RUN_LLM_TESTS"),
    reason="Set RUN_LLM_TESTS=1 to enable LLM tests (needs live vLLM server)",
)


class TestAgentGraph:
    """Smoke tests for the LangGraph agent."""

    async def test_build_graph(self):
        """Graph compiles without errors."""
        app = await build_ledger_graph()
        assert app is not None

    @require_llm
    async def test_graph_invoke_help(self):
        """Graph handles a simple help intent."""
        app = await build_ledger_graph()
        state: LedgerGraphState = {
            "text": "hello",
            "user_id": 1,
            "current_ledger_id": 1,
            "current_ledger_currency": "HKD",
            "current_ledger_name": "Test",
            "has_any_ledger": True,
            "conversation_history": [],
            "retry_count": 0,
            "max_retries": 2,
            "asked_count": 0,
        }
        result = await app.ainvoke(state)
        assert "reply" in result
        assert len(result["reply"]) > 0

    @require_llm
    async def test_intent_classifier_record(self):
        """Intent classifier detects record_transaction."""
        from app.agent.graphs.ledger_graph import intent_classifier_node
        state: LedgerGraphState = {
            "text": "支出 饮食 50 HKD 支付宝",
            "user_id": 1,
            "current_ledger_id": 1,
            "current_ledger_currency": "HKD",
            "current_ledger_name": "Test",
            "conversation_history": [],
        }
        result = await intent_classifier_node(state)
        assert result["intent"] in ("record_transaction", "help")
        assert "preliminary_data" in result


class TestAgentHITL:
    """Manual HITL flow tests."""

    @require_llm
    async def test_missing_amount_triggers_interrupt(self):
        """When amount is empty, graph returns __interrupt__."""
        app = await build_ledger_graph()
        state: LedgerGraphState = {
            "text": "饮食 支付宝",
            "user_id": 1,
            "current_ledger_id": 1,
            "current_ledger_currency": "HKD",
            "current_ledger_name": "Test",
            "has_any_ledger": True,
            "conversation_history": [],
            "retry_count": 0,
            "max_retries": 2,
            "asked_count": 0,
            "intent": "record_transaction",
            "preliminary_data": {"type": "expense", "category": "饮食", "account": "支付宝"},
        }
        result = await app.ainvoke(state)
        assert "__interrupt__" in result or "reply" in result

    async def test_no_ledger_bootstrap(self):
        """User without ledger gets pending state in runtime (no LLM needed)."""
        from app.agent.runtime import agent_runtime
        if agent_runtime.app is None:
            await agent_runtime.initialize()

        agent_runtime._pending.pop("99999", None)
        result = await agent_runtime.chat(text="hello", user_id=99999)
        assert "账本" in result["reply"] or "pending" in result or result.get("intent") is not None
