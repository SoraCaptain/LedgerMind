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
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from app.agent import runtime as runtime_module
from app.agent.config import settings as agent_settings
from app.agent.observability import observe_query, shutdown_tracing, trace_span
from app.agent.observability import tracing as tracing_module
from app.agent.runtime import agent_runtime

# Distinct from TEST_USER_ID=1 so persisted ChatMessage rows never pollute
# user-1 history tests (same pattern as test_category_correction.py).
_UID = 999


@pytest.fixture()
def offline_langfuse(monkeypatch):
    """Enable tracing in settings but stub the SDK surface: no real client,
    no threads, no network — tests the span/config contract only.
    Returns the fake client so observe_query tests can script it."""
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
    return fake_client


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


class TestObserveQuery:
    def test_disabled_never_touches_client(self, monkeypatch):
        monkeypatch.setattr(agent_settings, "enable_langfuse", False)
        import langfuse

        fake = MagicMock()
        monkeypatch.setattr(langfuse, "get_client", fake)
        observe_query("q", {"a": 1})({"b": 2})  # gate returns before any SDK import
        fake.assert_not_called()

    def test_no_active_trace_creates_nothing(self, offline_langfuse):
        offline_langfuse.get_current_trace_id.return_value = None
        observe_query("q", {"a": 1})({"b": 2})  # out-of-graph caller — no orphan trace
        offline_langfuse.start_observation.assert_not_called()

    def test_immediate_output_closes_span(self, offline_langfuse):
        offline_langfuse.get_current_trace_id.return_value = "t" * 32
        obs = MagicMock()
        offline_langfuse.start_observation.return_value = obs
        observe_query("account-resolved", {"name": "x"}, {"account_id": 3})
        offline_langfuse.start_observation.assert_called_once_with(
            name="account-resolved", as_type="span", input={"name": "x"}
        )
        obs.update.assert_called_once_with(output={"account_id": 3})
        obs.end.assert_called_once()

    def test_deferred_finish_closes_span(self, offline_langfuse):
        offline_langfuse.get_current_trace_id.return_value = "t" * 32
        obs = MagicMock()
        offline_langfuse.start_observation.return_value = obs
        finish = observe_query("report-summary-query", {"ledger_id": 1})
        obs.end.assert_not_called()  # stays open until the result is known
        finish({"count": 0})
        obs.update.assert_called_once_with(output={"count": 0})
        obs.end.assert_called_once()

    def test_client_failure_is_swallowed(self, offline_langfuse):
        offline_langfuse.get_current_trace_id.return_value = "t" * 32
        offline_langfuse.start_observation.side_effect = RuntimeError("sdk down")
        finish = observe_query("q", {})
        finish({})  # fail-soft: never raises into the chat path

    def test_finish_failure_is_swallowed(self, offline_langfuse):
        offline_langfuse.get_current_trace_id.return_value = "t" * 32
        obs = MagicMock()
        obs.update.side_effect = RuntimeError("sdk down")
        offline_langfuse.start_observation.return_value = obs
        observe_query("q", {})({"x": 1})  # must not raise

    def test_nests_under_the_emitting_node_run(self, offline_langfuse):
        from langchain_core.runnables.config import var_child_runnable_config

        handler = MagicMock()
        node_run_id = uuid.UUID("00000000-0000-0000-0000-00000000000a")
        callbacks = MagicMock()
        callbacks.parent_run_id = node_run_id
        handler_tok = tracing_module._current_handler.set(handler)
        child_tok = var_child_runnable_config.set({"callbacks": callbacks})
        try:
            finish = observe_query("report-summary-query", {"ledger_id": 1})
            start = handler.on_chain_start.call_args
            assert start.args == (None, {"ledger_id": 1})
            assert start.kwargs["parent_run_id"] == node_run_id
            assert start.kwargs["name"] == "report-summary-query"
            run_id = start.kwargs["run_id"]

            handler.on_chain_end.assert_not_called()  # closes with the result
            finish({"count": 0})
            end = handler.on_chain_end.call_args
            assert end.args == ({"count": 0},)
            assert end.kwargs["run_id"] == run_id
            assert end.kwargs["parent_run_id"] == node_run_id
        finally:
            tracing_module._current_handler.reset(handler_tok)
            var_child_runnable_config.reset(child_tok)

    def test_immediate_output_also_nests(self, offline_langfuse):
        from langchain_core.runnables.config import var_child_runnable_config

        handler = MagicMock()
        callbacks = MagicMock()
        callbacks.parent_run_id = uuid.UUID("00000000-0000-0000-0000-00000000000b")
        handler_tok = tracing_module._current_handler.set(handler)
        child_tok = var_child_runnable_config.set({"callbacks": callbacks})
        try:
            observe_query("account-resolved", {"name": "x"}, {"account_id": 3})
            assert handler.on_chain_start.call_args.kwargs["name"] == "account-resolved"
            assert handler.on_chain_end.call_args.args == ({"account_id": 3},)
        finally:
            tracing_module._current_handler.reset(handler_tok)
            var_child_runnable_config.reset(child_tok)

    def test_handler_without_node_context_falls_back_to_client(
        self, offline_langfuse
    ):
        handler = MagicMock()
        handler_tok = tracing_module._current_handler.set(handler)
        try:
            offline_langfuse.get_current_trace_id.return_value = "t" * 32
            offline_langfuse.start_observation.return_value = MagicMock()
            finish = observe_query("q", {})
            finish({"x": 1})
            handler.on_chain_start.assert_not_called()  # no node run to nest under
            assert offline_langfuse.start_observation.called
        finally:
            tracing_module._current_handler.reset(handler_tok)


class TestQueryProvenance:
    """Nodes must emit their DB-query provenance (ledger_id, window, filters,
    resolver tier) — these payloads answer 'how was this output computed'."""

    @staticmethod
    def _recorder(monkeypatch, module):
        """Capture (name, input, output) triples: output fills in when the
        call site invokes the returned finish callable."""
        events = []

        def fake_observe_query(name, params, output=None):
            events.append([name, params, output])

            def finish(result):
                events[-1][2] = result

            return finish

        monkeypatch.setattr(module, "observe_query", fake_observe_query)
        return events

    async def test_report_summary_emits_ledger_and_window(self, monkeypatch):
        from app.agent.graphs.nodes import reports as reports_module

        events = self._recorder(monkeypatch, reports_module)
        now = datetime.utcnow()
        state = {
            "user_id": 1,
            "current_ledger_id": 1,
            "current_ledger_name": "TestLedger",
            "current_ledger_currency": "CNY",
            "preliminary_data": {"period": "month"},
        }
        await reports_module.report_summary_node(state)

        led = next(e for e in events if e[0] == "ledger-resolved")
        assert led[1] == {"target": "", "source": "current-ledger"}
        assert led[2] == {
            "ledger_id": 1,
            "ledger_name": "TestLedger",
            "currency": "CNY",
        }
        q = next(e for e in events if e[0] == "report-summary-query")
        assert q[1]["ledger_id"] == 1
        assert q[1]["period"] == "month"
        assert q[1]["txn_date_from"].startswith(f"{now:%Y-%m}-01T00:00:00")
        assert q[1]["txn_date_to"] is None
        assert q[1]["include_off_book"] is False
        assert q[1]["display_currency"] == "CNY"
        assert q[1]["fx"] == 1.0
        assert q[2]["count"] == 0
        assert q[2]["net"] == 0.0
        assert q[2]["off_book_expense_excluded"] == 0

    async def test_query_transactions_emits_final_tool_args(self, monkeypatch):
        from app.agent.graphs.nodes import transactions as tx_module

        events = self._recorder(monkeypatch, tx_module)
        state = {
            "user_id": 1,
            "current_ledger_id": 1,
            "current_ledger_name": "TestLedger",
            "current_ledger_currency": "CNY",
            "preliminary_data": {},
        }
        await tx_module.query_transactions_node(state)

        q = next(e for e in events if e[0] == "query-transactions")
        assert q[1] == {
            "ledger_id": 1,
            "tx_type": None,
            "category_id": None,
            "uncategorized": False,
            "account_id": None,
            "limit": 10,
            "order_by": None,
        }
        assert q[2] == {"returned": 0, "error": None}

    def test_resolve_account_emits_tier(self, db, monkeypatch):
        from app.agent.graphs import resolvers as resolvers_module
        from app.models.account import Account, AccountType

        events = self._recorder(monkeypatch, resolvers_module)
        db.add(Account(user_id=1, name="支付宝", type=AccountType.cash,
                       default_currency="CNY"))
        db.flush()

        acc, reason = resolvers_module._resolve_account(db, "支付宝", 1)
        assert reason == "exact"
        name, params, out = events[-1]
        assert name == "account-resolved"
        assert params == {"name": "支付宝"}
        assert out == {"reason": "exact", "account_id": acc.id}

        resolvers_module._resolve_account(db, "不存在", 1)
        assert events[-1][1] == {"name": "不存在"}
        assert events[-1][2] == {"reason": "not_found", "account_id": None}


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
