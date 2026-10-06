"""Langfuse tracing (SDK v4): trace_span factory + runtime ainvoke wiring.

The factory must degrade to yielding None when disabled/unconfigured (chat
flow never breaks). When enabled it wraps the invocation in an enclosing
observation + propagate_attributes and yields a RunnableConfig whose
metadata carries the langfuse_* correlating keys.

The real OTel client is a process-wide singleton that cannot be revived
after shutdown (SDK deadlock on reuse) — so exactly ONE test here
(`TestClientLifecycle`, last in file) touches a real client; everything
else stubs the SDK surface and stays offline.
"""

import threading
import time
from contextlib import contextmanager, nullcontext
from unittest.mock import MagicMock

import pytest

from app.agent import runtime as runtime_module
from app.agent.config import settings as agent_settings
from app.agent.observability import shutdown_tracing, trace_span
from app.agent.observability import tracing as tracing_module
from app.agent.runtime import agent_runtime

# Distinct from TEST_USER_ID=1 so persisted ChatMessage rows never pollute
# user-1 history tests (same pattern as test_category_correction.py).
_UID = 999


@pytest.fixture
def offline_langfuse(monkeypatch):
    """Enable tracing in settings but stub the SDK surface: no real client,
    no threads, no network — tests the span/config contract only."""
    monkeypatch.setattr(agent_settings, "enable_langfuse", True)
    monkeypatch.setattr(agent_settings, "langfuse_public_key", "pk-lf-test")
    monkeypatch.setattr(agent_settings, "langfuse_secret_key", "sk-lf-test")
    monkeypatch.setattr(agent_settings, "langfuse_host", "https://cloud.langfuse.com")
    monkeypatch.setattr(tracing_module, "_client_dead", False)
    monkeypatch.setattr(tracing_module, "_client_ready", False)
    monkeypatch.setattr(tracing_module, "_ensure_client", lambda: None)
    fake_client = MagicMock()
    fake_client.start_as_current_observation = lambda **kw: nullcontext()
    import langfuse

    monkeypatch.setattr(langfuse, "get_client", lambda: fake_client)
    monkeypatch.setattr("langfuse.propagate_attributes", lambda **kw: nullcontext())
    monkeypatch.setattr(
        "langfuse.langchain.CallbackHandler", lambda *a, **k: MagicMock()
    )


class TestTraceSpan:
    def test_disabled_yields_none(self, monkeypatch):
        monkeypatch.setattr(agent_settings, "enable_langfuse", False)
        with trace_span(user_id=1) as cfg:
            assert cfg is None

    def test_enabled_but_missing_keys_yields_none(self, monkeypatch):
        monkeypatch.setattr(agent_settings, "enable_langfuse", True)
        monkeypatch.setattr(agent_settings, "langfuse_public_key", "")
        monkeypatch.setattr(agent_settings, "langfuse_secret_key", "")
        with trace_span(user_id=1) as cfg:
            assert cfg is None

    def test_dead_client_yields_none(self, offline_langfuse, monkeypatch):
        monkeypatch.setattr(tracing_module, "_client_dead", True)
        with trace_span(user_id=1) as cfg:
            assert cfg is None

    def test_setup_failure_degrades_to_untraced(self, offline_langfuse, monkeypatch):
        def boom():
            raise RuntimeError("sdk missing")

        monkeypatch.setattr("langfuse.propagate_attributes", boom)
        with trace_span(user_id=1) as cfg:  # must not raise into the chat path
            assert cfg is None

    def test_enabled_yields_config_with_langfuse_keys(self, offline_langfuse):
        with trace_span(user_id=7, sender="+85212345678") as cfg:
            assert cfg is not None
            assert len(cfg["callbacks"]) == 1  # type: ignore[index]
            md = cfg["metadata"]  # type: ignore[index]
            # v4 contract: correlating attributes as langfuse_* metadata keys,
            # read by the handler at the root run
            assert md["langfuse_trace_name"] == "agent-chat"
            assert md["langfuse_user_id"] == "7"
            # session_id aligns with ChatMessage.session_id for trace↔history joins
            assert md["langfuse_session_id"] == "user:7"
            # sender is masked — raw phone numbers must not reach the tracing service
            assert md["sender"] == "+852***678"


class TestShutdownLatch:
    def test_shutdown_without_client_is_a_noop(self):
        shutdown_tracing()

    def test_shutdown_latches_off(self, offline_langfuse):
        with trace_span(user_id=1) as cfg:
            assert cfg is not None
        shutdown_tracing()
        assert tracing_module._client_dead is True
        with trace_span(user_id=1) as cfg:  # one-way: stays off
            assert cfg is None


def _stub_graph(monkeypatch, result):
    """Replace agent_runtime.app with a plain async callable: the config is
    recorded but no langchain machinery fires, so tracing never runs."""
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
    async def test_config_passed_through_to_ainvoke(self, monkeypatch):
        sentinel = {"callbacks": [MagicMock()], "metadata": {"langfuse_user_id": "1"}}

        @contextmanager
        def fake_span(*a, **k):
            yield sentinel

        calls = _stub_graph(monkeypatch, {"reply": "stub-reply", "intent": "create_ledger"})
        monkeypatch.setattr(runtime_module, "trace_span", fake_span)

        reply = await agent_runtime.chat("hello", user_id=_UID)
        assert reply["reply"] == "stub-reply"
        assert len(calls) == 1
        assert calls[0]["config"] is sentinel

    async def test_disabled_tracing_means_no_config(self, monkeypatch):
        @contextmanager
        def fake_span(*a, **k):
            yield None

        calls = _stub_graph(monkeypatch, {"reply": "stub-reply", "intent": "create_ledger"})
        monkeypatch.setattr(runtime_module, "trace_span", fake_span)

        await agent_runtime.chat("hello", user_id=_UID)
        assert len(calls) == 1
        assert calls[0]["config"] is None

    async def test_user_and_sender_reach_the_factory(self, monkeypatch):
        """chat() must forward its resolved user and sender into trace_span."""
        calls = _stub_graph(monkeypatch, {"reply": "stub-reply", "intent": "create_ledger"})
        seen = {}

        @contextmanager
        def fake_span(user_id, sender=None):
            seen.update(user_id=user_id, sender=sender)
            yield None

        monkeypatch.setattr(runtime_module, "trace_span", fake_span)
        await agent_runtime.chat("hello", user_id=_UID, sender="+85299998888")
        assert seen == {"user_id": _UID, "sender": "+85299998888"}
        assert len(calls) == 1


class TestClientLifecycle:
    """The ONLY real-client test in the file (SDK manager is a singleton;
    reuse-after-shutdown deadlocks, so the lifecycle runs once, last)."""

    def test_client_is_singleton_and_shutdown_reaps(self, monkeypatch):
        monkeypatch.setattr(agent_settings, "enable_langfuse", True)
        monkeypatch.setattr(agent_settings, "langfuse_public_key", "pk-lf-test")
        monkeypatch.setattr(agent_settings, "langfuse_secret_key", "sk-lf-test")
        monkeypatch.setattr(agent_settings, "langfuse_host", "https://cloud.langfuse.com")
        monkeypatch.setattr(tracing_module, "_client_dead", False)
        monkeypatch.setattr(tracing_module, "_client_ready", False)

        baseline = threading.active_count()
        with trace_span(user_id=1):  # initializes the client
            pass
        deadline = time.monotonic() + 2.0
        while threading.active_count() <= baseline and time.monotonic() < deadline:
            time.sleep(0.05)
        with_client = threading.active_count()
        assert with_client > baseline  # exporter/media threads exist

        # v2 leaked 3 threads per handler; v4 spans must be thread-neutral
        for i in range(5):
            with trace_span(user_id=i):
                pass
        assert threading.active_count() == with_client

        shutdown_tracing()
        deadline = time.monotonic() + 5.0
        while threading.active_count() >= with_client and time.monotonic() < deadline:
            time.sleep(0.05)
        # some SDK threads may linger by design; the bulk must be reaped
        assert threading.active_count() < with_client
