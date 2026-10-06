"""Langfuse tracing: handler factory + runtime ainvoke wiring.

The factory must degrade to None when disabled/unconfigured (chat flow never
breaks), and runtime.chat must pass the handler into langgraph's ainvoke as
a callback so one trace spans classifier → router → handler nodes. The
handler's langfuse client threads must not outlive the chat (one handler per
call, reaped by _invoke's shutdown).
"""

import threading
import time
from unittest.mock import MagicMock

import pytest

from app.agent import runtime as runtime_module
from app.agent.config import settings as agent_settings
from app.agent.observability import get_tracing_handler
from app.agent.runtime import agent_runtime

# Distinct from TEST_USER_ID=1 so persisted ChatMessage rows never pollute
# user-1 history tests (same pattern as test_category_correction.py).
_UID = 999


@pytest.fixture
def langfuse_enabled(monkeypatch):
    monkeypatch.setattr(agent_settings, "enable_langfuse", True)
    monkeypatch.setattr(agent_settings, "langfuse_public_key", "pk-lf-test")
    monkeypatch.setattr(agent_settings, "langfuse_secret_key", "sk-lf-test")
    monkeypatch.setattr(agent_settings, "langfuse_host", "https://cloud.langfuse.com")


class TestGetTracingHandler:
    def test_disabled_returns_none(self, monkeypatch):
        monkeypatch.setattr(agent_settings, "enable_langfuse", False)
        assert get_tracing_handler(user_id=1) is None

    def test_enabled_but_missing_keys_returns_none(self, monkeypatch):
        monkeypatch.setattr(agent_settings, "enable_langfuse", True)
        monkeypatch.setattr(agent_settings, "langfuse_public_key", "")
        monkeypatch.setattr(agent_settings, "langfuse_secret_key", "")
        assert get_tracing_handler(user_id=1) is None

    def test_enabled_returns_handler_bound_to_user(self, langfuse_enabled):
        handler = get_tracing_handler(user_id=7, sender="+85212345678")
        assert handler is not None
        assert handler.trace_name == "agent-chat"
        assert handler.user_id == "7"
        # session_id aligns with ChatMessage.session_id for trace↔history joins
        assert handler.session_id == "user:7"
        # sender is masked — raw phone numbers must not reach the tracing service
        assert handler.metadata == {"sender": "+852***678"}
        handler.langfuse.shutdown()  # reap the client's consumer threads


def _stub_graph(monkeypatch, result):
    """Replace agent_runtime.app with a plain async callable: the callbacks
    config is recorded but no langchain machinery fires, so a real handler
    stays event-free and its shutdown never touches the network."""
    calls = []

    async def stub_ainvoke(state, config=None):
        calls.append({"state": state, "config": config})
        return result

    class StubApp:
        ainvoke = staticmethod(stub_ainvoke)

    monkeypatch.setattr(agent_runtime, "app", StubApp())
    monkeypatch.setattr(agent_runtime, "memory_managers", {})
    monkeypatch.setattr(agent_runtime, "_pending", {})
    return calls


class TestRuntimeInvokeWiring:
    async def _chat_with_stub_graph(self, monkeypatch, handler):
        calls = _stub_graph(monkeypatch, {"reply": "stub-reply", "intent": "create_ledger"})
        monkeypatch.setattr(runtime_module, "get_tracing_handler", lambda *a, **k: handler)

        reply = await agent_runtime.chat("hello", user_id=_UID)
        assert reply["reply"] == "stub-reply"
        assert len(calls) == 1
        return calls[0]["config"]

    async def test_handler_passed_as_callback_and_shut_down(self, monkeypatch):
        handler = MagicMock()
        config = await self._chat_with_stub_graph(monkeypatch, handler)
        assert config == {"callbacks": [handler]}
        handler.langfuse.shutdown.assert_called_once()

    async def test_none_handler_means_no_callbacks(self, monkeypatch):
        config = await self._chat_with_stub_graph(monkeypatch, None)
        assert config is None


class TestHandlerLifecycle:
    def test_shutdown_reaps_client_threads(self, langfuse_enabled):
        """A handler's langfuse client spawns consumer threads; shutdown()
        must join them all back to the pre-handler baseline."""
        baseline = threading.active_count()
        handler = get_tracing_handler(user_id=1)
        assert handler is not None
        self._poll(lambda: threading.active_count() > baseline)
        handler.langfuse.shutdown()
        self._poll(lambda: threading.active_count() <= baseline)

    async def test_invoke_shuts_down_real_handler(self, monkeypatch, langfuse_enabled):
        """Through the real chat path: _invoke must call langfuse.shutdown()
        on the handler the real factory produced (one handler per call)."""
        real_factory = runtime_module.get_tracing_handler
        shutdown_calls = []

        def factory_with_spy(*args, **kwargs):
            h = real_factory(*args, **kwargs)
            orig = h.langfuse.shutdown
            h.langfuse.shutdown = lambda: (shutdown_calls.append(1), orig())[-1]
            return h

        _stub_graph(monkeypatch, {"reply": "stub-reply", "intent": "create_ledger"})
        monkeypatch.setattr(runtime_module, "get_tracing_handler", factory_with_spy)

        reply = await agent_runtime.chat("hello", user_id=_UID)
        assert reply["reply"] == "stub-reply"
        assert shutdown_calls == [1]

    @staticmethod
    def _poll(condition, timeout=2.0):
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert condition()
