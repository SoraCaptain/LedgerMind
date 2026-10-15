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


class _FakeLLM:
    """Minimal stand-in for the ChatOpenAI client — returns canned classifier JSON."""

    def __init__(self, payload: str):
        self.payload = payload

    async def ainvoke(self, messages):
        class _Resp:
            content = self.payload

        return _Resp()


def _patch_llm(monkeypatch, payload: str):
    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM(payload),
    )


def _base_state(**overrides) -> LedgerGraphState:
    base: dict = {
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
    base.update(overrides)
    return LedgerGraphState(**base)  # type: ignore[call-arg]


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

    async def test_low_confidence_input_returns_help_not_crash(self, monkeypatch):
        """Regression: unrecognized input (e.g. 「修改八达通余额」) must not raise
        InvalidUpdateError "Must write to at least one of [...]"."""
        _patch_llm(
            monkeypatch,
            '{"intent": "help", "confidence": 0.2, "data": {}, '
            '"detected_currency": null, "currency_mismatch": false}',
        )
        app = await build_ledger_graph()
        result = await app.ainvoke(
            _base_state(text="修改八达通余额", intent="help", intent_confidence=0.2)
        )
        assert "reply" in result
        assert len(result["reply"]) > 0

    async def test_missing_amount_surfaces_pending_interrupt(self, monkeypatch):
        """Regression: HITL marker must survive langgraph 0.1.5 output filtering —
        a record with no amount asks for it instead of silently returning 完成。."""
        _patch_llm(
            monkeypatch,
            '{"intent": "record_transaction", "confidence": 0.95, '
            '"data": {"type": "expense", "category": "饮食"}, '
            '"detected_currency": null, "currency_mismatch": false}',
        )
        app = await build_ledger_graph()
        result = await app.ainvoke(_base_state(text="记录午餐"))
        assert result.get("pending_interrupt_reason") is not None
        assert result.get("intent") == "record_transaction"


class TestAgentHITL:
    """Manual HITL flow tests."""

    @require_llm
    async def test_missing_amount_triggers_interrupt(self):
        """When amount is empty, graph returns pending_interrupt_reason."""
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
        assert "pending_interrupt_reason" in result or "reply" in result

    @require_llm
    async def test_no_ledger_bootstrap(self):
        """User without ledger gets soft prompt + pending state (now via LLM classifier)."""
        from app.agent.runtime import agent_runtime
        if agent_runtime.app is None:
            await agent_runtime.initialize()

        agent_runtime._pending.pop("99999", None)
        result = await agent_runtime.chat(text="hello", user_id=99999)
        assert "账本" in result["reply"] or "pending" in result or result.get("intent") is not None

    @require_llm
    async def test_first_message_explicit_create_ledger(self):
        """User's first message is 「创建账本 测试 HKD」 — graph creates ledger directly."""
        from app.agent.runtime import agent_runtime
        from app.database import SessionLocal
        from app.models.ledger import Ledger

        if agent_runtime.app is None:
            await agent_runtime.initialize()

        uid = "99998"
        agent_runtime._pending.pop(uid, None)

        result = await agent_runtime.chat(text="创建账本 测试 HKD", user_id=99998)
        assert result.get("intent") == "create_ledger"
        assert "已创建" in result["reply"]

        # Verify ledger exists in DB
        db = SessionLocal()
        try:
            ledger = db.query(Ledger).filter(Ledger.owner_id == 99998).first()
            assert ledger is not None
            assert ledger.name == "测试"
            assert ledger.currency == "HKD"
        finally:
            db.close()

    @require_llm
    async def test_first_message_record_intent_gets_soft_prompt(self):
        """User with no ledger saying 「支出 午餐 50 HKD」 gets soft prompt + pending."""
        from app.agent.runtime import agent_runtime

        if agent_runtime.app is None:
            await agent_runtime.initialize()

        uid = "99997"
        agent_runtime._pending.pop(uid, None)

        result = await agent_runtime.chat(text="支出 午餐 50 HKD 支付宝", user_id=99997)
        # Should get soft prompt, not the old canned one
        assert "账本" in result["reply"]
        assert result.get("pending") is True
        # Should NOT be create_ledger intent
        assert result.get("intent") != "create_ledger"


class TestUpdateEmptyUpdates:
    """A misrouted refund-pick "#279" can land here with updates={} — the
    zero-field PUT would report ✅ and mask the misroute. Empty updates must
    ask which field instead."""

    async def test_empty_updates_asks_which_field(self):
        from app.agent.graphs.ledger_graph import update_or_delete_node

        result = await update_or_delete_node(_base_state(
            intent="update_or_delete_transaction",
            preliminary_data={"action": "update", "tx_id": 279, "updates": {}},
        ))
        assert "已更新" not in result.get("reply", "")
        assert result["pending_interrupt_reason"].startswith("要改交易 #279 的哪一项？")
        # tx_id parks with the pending so the follow-up resumes with it
        assert result["preliminary_data"] == {"action": "update", "tx_id": 279}
        assert result["intent"] == "update_or_delete_transaction"

    async def test_all_null_updates_count_as_empty(self):
        from app.agent.graphs.ledger_graph import update_or_delete_node

        result = await update_or_delete_node(_base_state(
            intent="update_or_delete_transaction",
            preliminary_data={"action": "update", "tx_id": 279,
                              "updates": {"title": None, "category": ""}},
        ))
        assert "pending_interrupt_reason" in result
        assert "已更新" not in result.get("reply", "")

    async def test_empty_updates_ask_caps_at_two_rounds(self):
        """After two parked asks (asked_count reaches 2) a still-empty round
        gets a terminal how-to, not another question — mirrors the refund
        re-ask cap."""
        from app.agent.graphs.ledger_graph import update_or_delete_node

        result = await update_or_delete_node(_base_state(
            intent="update_or_delete_transaction", asked_count=2,
            preliminary_data={"action": "update", "tx_id": 279, "updates": {}},
        ))
        assert "pending_interrupt_reason" not in result
        assert result["reply"].startswith("请直接说明要改交易 #279 的哪一项")

    async def test_nondict_updates_treated_as_empty(self):
        """A malformed non-dict updates payload asks instead of crashing on
        .values() / ** later."""
        from app.agent.graphs.ledger_graph import update_or_delete_node

        result = await update_or_delete_node(_base_state(
            intent="update_or_delete_transaction",
            preliminary_data={"action": "update", "tx_id": 279, "updates": ["金额"]},
        ))
        assert result["pending_interrupt_reason"].startswith("要改交易 #279 的哪一项？")

    async def test_nonempty_updates_still_update(self, monkeypatch):
        from app.agent.graphs.ledger_graph import update_or_delete_node

        class _Tool:
            def invoke(self, args):
                assert args["tx_id"] == 279 and args["title"] == "午餐"
                assert args["user_id"] == 1  # identity rides last, unbeatable
                return '{"ok": true}'

        import app.agent.graphs.nodes.transactions as txn_nodes
        monkeypatch.setattr(txn_nodes, "update_transaction", _Tool())
        result = await update_or_delete_node(_base_state(
            intent="update_or_delete_transaction",
            preliminary_data={"action": "update", "tx_id": 279,
                              "updates": {"title": "午餐"}},
        ))
        assert result["reply"] == "✅ 已更新交易 #279"


class TestBudgetAdviceReply:
    """Regression: budget_advice must end with a concrete, copy-pasteable
    「设置预算 ...」 command (no literal '...' placeholder) and must not crash
    on a null total_limit."""

    async def test_advice_reply_contains_concrete_command(self):
        from app.agent.graphs.ledger_graph import budget_node

        result = await budget_node(_base_state(
            intent="budget_advice",
            current_ledger_currency="CNY",
            preliminary_data={"total_limit": 10000},
        ))
        reply = result["reply"]
        assert "预算建议" in reply
        assert "设置预算" in reply
        assert "..." not in reply
        assert "10,000" in reply

    async def test_advice_null_total_limit_defaults(self):
        from app.agent.graphs.ledger_graph import budget_node

        result = await budget_node(_base_state(
            intent="budget_advice",
            current_ledger_currency="CNY",
            preliminary_data={"total_limit": None},
        ))
        assert "10,000" in result["reply"]
        assert "设置预算" in result["reply"]
