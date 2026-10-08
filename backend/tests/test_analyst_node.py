"""Analyst node — the hand-rolled tool-calling loop: tool dispatch with
server-side identity, ToolMessage feedback, round cap, and end-to-end routing
through the classifier's `analysis` intent."""

import json

import pytest

pytestmark = pytest.mark.asyncio

from langchain_core.messages import AIMessage

from app.agent.config import settings as agent_settings
from app.agent.graphs.nodes.analyst import (
    _run_analysis_tool,
    analyst_node,
)
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.transaction import Transaction, TransactionType
from tests.conftest import TEST_USER_ID

from datetime import datetime, timedelta
from decimal import Decimal


def _mk_account(name: str) -> int:
    db = SessionLocal()
    try:
        acc = Account(user_id=TEST_USER_ID, name=name, type=AccountType.cash, default_currency="CNY")
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc.id
    finally:
        db.close()


def _cleanup_account(acc_id: int) -> None:
    db = SessionLocal()
    try:
        db.query(Transaction).filter(
            (Transaction.account_id == acc_id) | (Transaction.to_account_id == acc_id)
        ).delete(synchronize_session=False)
        acc = db.get(Account, acc_id)
        if acc:
            db.delete(acc)
        db.commit()
    finally:
        db.close()


def _state(text: str = "这个月和上个月哪个分类花得多？") -> dict:
    return {
        "text": text, "user_id": TEST_USER_ID,
        "current_ledger_id": 1, "current_ledger_currency": "CNY",
        "current_ledger_name": "TestLedger", "has_any_ledger": True,
        "conversation_history": [], "retry_count": 0, "max_retries": 2,
        "asked_count": 0, "preliminary_data": {},
    }


def _scripted_llm(monkeypatch, responses: list):
    """get_text_llm stand-in whose bind_tools(...)().ainvoke() walks a script.
    Records every prompt batch so tests can assert what the LLM saw."""
    seen: list = []

    class _Bound:
        async def ainvoke(self, messages):
            seen.append(messages)
            return responses[min(len(seen) - 1, len(responses) - 1)]

    class _Fake:
        def bind_tools(self, tools):
            return _Bound()

    monkeypatch.setattr("app.agent.graphs.nodes.analyst.get_text_llm", lambda temperature=0.0: _Fake())
    return seen


async def test_loop_executes_tool_and_feeds_result_back(monkeypatch, db):
    r1 = AIMessage(content="", tool_calls=[
        {"name": "calculator_tool", "args": {"expression": "128*0.85"}, "id": "c1"},
    ])
    r2 = AIMessage(content="128×0.85 = 108.80")
    seen = _scripted_llm(monkeypatch, [r1, r2])

    result = await analyst_node(_state("帮我算 128*0.85"))
    assert "108.80" in result["reply"]
    # round 2's prompt contains the ToolMessage with the tool's real output
    round2 = seen[1]
    tool_msgs = [m for m in round2 if getattr(m, "type", "") == "tool"]
    assert len(tool_msgs) == 1 and tool_msgs[0].tool_call_id == "c1"
    assert json.loads(tool_msgs[0].content)["result"] == "108.80"


async def test_server_side_identity_overrides_llm_args(monkeypatch, db):
    """Hostile user_id AND ledger_id must both be overridden. Observability:
    spend_forecast's budget row is user-scoped (hostile user → budget None),
    monthly_summary's data is ledger-scoped (hostile ledger → empty)."""
    from app.models.budget import Budget

    acc = _mk_account("AN越权账户")
    now = datetime.utcnow()
    db2 = SessionLocal()
    try:
        db2.add(Transaction(
            type=TransactionType.expense, user_id=TEST_USER_ID, ledger_id=1, account_id=acc,
            original_amount=42, currency="CNY", base_amount=42, base_currency="CNY",
            title="AN种子", txn_date=now - timedelta(days=1),
        ))
        db2.flush()
        db2.add(Budget(user_id=TEST_USER_ID, ledger_id=1, period=now.strftime("%Y%m"),
                       total_limit=Decimal("1000")))
        db2.commit()
    finally:
        db2.close()

    try:
        hostile = {"user_id": 99999, "ledger_id": 2}
        fc = json.loads(_run_analysis_tool(
            {"name": "spend_forecast_tool", "args": dict(hostile)}, TEST_USER_ID, 1,
        ))
        assert "error" not in fc
        assert fc["total"]["budget"] == 1000.0  # user-1 budget found — 99999 lost
        assert fc["total"]["spent"] == 42.0

        summary = json.loads(_run_analysis_tool(
            {"name": "monthly_summary_tool",
             "args": {**hostile, "month": now.strftime("%Y%m")}},
            TEST_USER_ID, 1,
        ))
        assert summary["expense_total"] == 42.0  # ledger-1 data — 2 lost
    finally:
        _cleanup_account(acc)
        db3 = SessionLocal()
        try:
            db3.query(Budget).filter(Budget.user_id == TEST_USER_ID).delete(synchronize_session=False)
            db3.commit()
        finally:
            db3.close()


async def test_unknown_tool_becomes_error_feedback(monkeypatch, db):
    r1 = AIMessage(content="", tool_calls=[
        {"name": "delete_transaction", "args": {"tx_id": 1}, "id": "c1"},
    ])
    r2 = AIMessage(content="我不能删除数据，只能分析。")
    seen = _scripted_llm(monkeypatch, [r1, r2])

    result = await analyst_node(_state())
    assert "分析" in result["reply"]
    tool_msgs = [m for m in seen[1] if getattr(m, "type", "") == "tool"]
    assert "error" in tool_msgs[0].content  # fed back, loop continued


async def test_round_cap_terminates(monkeypatch, db):
    """Always-NEW tool calls burn the configured ceiling; small cap keeps it
    fast. Repeating the SAME call would terminate earlier via stall detection
    (see test_stall_terminates_early)."""
    monkeypatch.setattr(agent_settings, "analyst_max_tool_rounds", 3)
    fresh = [
        AIMessage(content="", tool_calls=[
            {"name": "calculator_tool", "args": {"expression": f"1+{i}"}, "id": f"c{i}"},
        ])
        for i in range(3)
    ]
    _scripted_llm(monkeypatch, fresh)

    result = await analyst_node(_state("一直调工具"))
    assert "上限" in result["reply"]


async def test_stall_terminates_early(monkeypatch, db):
    """The same exact call repeated adds no information — the loop must stop
    at round 2 with the stall message, not burn the whole ceiling."""
    monkeypatch.setattr(agent_settings, "analyst_max_tool_rounds", 5)
    same = AIMessage(content="", tool_calls=[
        {"name": "calculator_tool", "args": {"expression": "1+1"}, "id": "cx"},
    ])
    seen = _scripted_llm(monkeypatch, [same])

    result = await analyst_node(_state("原地重复"))
    assert "重复" in result["reply"]
    assert len(seen) == 2  # round 1 records the call, round 2 repeats → stop


async def test_repeat_plus_new_call_is_progress(monkeypatch, db):
    """A round mixing one repeated call with one new call still counts as
    progress — only fully-repeated rounds stall."""
    r1 = AIMessage(content="", tool_calls=[
        {"name": "calculator_tool", "args": {"expression": "1+1"}, "id": "c1"},
    ])
    r2 = AIMessage(content="", tool_calls=[
        {"name": "calculator_tool", "args": {"expression": "1+1"}, "id": "c2"},  # repeat
        {"name": "calculator_tool", "args": {"expression": "2*3"}, "id": "c3"},  # new
    ])
    r3 = AIMessage(content="6")
    seen = _scripted_llm(monkeypatch, [r1, r2, r3])

    result = await analyst_node(_state("混合"))
    assert result["reply"] == "6"
    assert len(seen) == 3  # the mixed round did not terminate the loop


async def test_ungrounded_numeric_answer_is_nudged_then_grounded(monkeypatch, db):
    """An answer reporting numbers with ZERO tool calls is fabricated by
    definition — the node injects one corrective round, and the grounded
    re-answer wins."""
    fab = AIMessage(content="📊 总支出：102,623.24 JPY\n- 09-20: 1,000.00 JPY")
    grounded = AIMessage(content="", tool_calls=[
        {"name": "calculator_tool", "args": {"expression": "190+140"}, "id": "c1"},
    ])
    final = AIMessage(content="两笔奶茶合计 330.00 JPY。")
    seen = _scripted_llm(monkeypatch, [fab, grounded, final])

    result = await analyst_node(_state("分析一下，我这次去日本玩，花了多少钱"))

    assert result["reply"] == "两笔奶茶合计 330.00 JPY。"
    nudge = [m for m in seen[1] if getattr(m, "type", "") == "human"]
    assert any("没有调用任何工具" in m.content for m in nudge)
    tool_msgs = [m for m in seen[2] if getattr(m, "type", "") == "tool"]
    assert len(tool_msgs) == 1  # the nudged round really executed the tool


async def test_ungrounded_numeric_answer_refused_after_nudge(monkeypatch, db):
    """Doubling down on ungrounded numbers after the corrective round —
    refuse rather than ship them; exactly two LLM rounds total."""
    fab = AIMessage(content="总支出：102,623.24 JPY。")
    seen = _scripted_llm(monkeypatch, [fab, fab])

    result = await analyst_node(_state("分析一下，我这次去日本玩，花了多少钱"))

    assert len(seen) == 2
    assert "102,623.24" not in result["reply"]
    assert "工具" in result["reply"]


async def test_ungrounded_answer_without_digits_passes(monkeypatch, db):
    """A no-tool answer without any digits (clarification/meta) is
    legitimate — accepted as-is, no wasted nudge round."""
    ans = AIMessage(content="你想分析哪个月、哪个账本的支出？告诉我范围我来查。")
    seen = _scripted_llm(monkeypatch, [ans])

    result = await analyst_node(_state("帮我分析分析"))

    assert result["reply"] == ans.content
    assert len(seen) == 1


async def test_e2e_routes_through_analysis_intent(monkeypatch, db):
    """Classifier says analysis → graph routes to the analyst node → its LLM
    (patched at the consumer) produces the final reply. Runs on a dedicated
    high user id (test_agent.py precedent) so persisted ChatMessage rows stay
    out of user-1 history tests."""
    uid = 99995
    db2 = SessionLocal()
    try:
        from app.models.ledger import Ledger
        from app.models.user import User

        db2.add(User(id=uid, phone="15500000995"))
        db2.flush()
        ledger = Ledger(owner_id=uid, name="AN账本", currency="CNY")
        db2.add(ledger)
        db2.flush()
        db2.get(User, uid).last_ledger_id = ledger.id
        db2.commit()
    finally:
        db2.close()

    class _ClassifierFake:
        async def ainvoke(self, messages):
            class _Resp:
                content = ('{"intent": "analysis", "confidence": 0.9, "data": {}, '
                           '"detected_currency": null, "currency_mismatch": false}')

            return _Resp()

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _ClassifierFake(),
    )
    fetch = AIMessage(content="", tool_calls=[
        {"name": "calculator_tool", "args": {"expression": "140*30"}, "id": "c1"},
    ])
    final = AIMessage(content="按当前速度月底预计支出 4200.00 CNY。")
    _scripted_llm(monkeypatch, [fetch, final])

    from app.agent.runtime import agent_runtime

    agent_runtime.memory_managers.pop(f"user:{uid}", None)
    agent_runtime._pending.pop(str(uid), None)
    if agent_runtime.app is None:
        await agent_runtime.initialize()
    try:
        r = await agent_runtime.chat(text="按现在的速度月底会花多少", user_id=uid)
        assert "4200.00" in r["reply"]
        assert r.get("intent") == "analysis"
    finally:
        agent_runtime._pending.pop(str(uid), None)
        db3 = SessionLocal()
        try:
            from app.models.chat_message import ChatMessage

            db3.query(ChatMessage).filter(ChatMessage.user_id == uid).delete(synchronize_session=False)
            db3.query(Transaction).filter(Transaction.user_id == uid).delete(synchronize_session=False)
            db3.query(Ledger).filter(Ledger.owner_id == uid).delete(synchronize_session=False)
            db3.query(User).filter(User.id == uid).delete(synchronize_session=False)
            db3.commit()
        finally:
            db3.close()


async def test_followup_context_precedes_current_text(monkeypatch, db):
    """Elliptical follow-ups keep their referent: the prior exchange must
    reach the analyst's prompt ahead of the current question, and the
    trailing memory copy of the current question must be stripped."""
    final = AIMessage(content="上月饮食 200.00 CNY，本月多花 100.00。")
    fetch = AIMessage(content="", tool_calls=[
        {"name": "monthly_summary_tool", "args": {"month": "202610"}, "id": "c1"},
    ])
    seen = _scripted_llm(monkeypatch, [fetch, final])
    state = _state("那和上个月比呢？")
    state["conversation_history"] = [
        {"role": "user", "content": "这个月饮食花了多少"},
        {"role": "assistant", "content": "本月饮食共 300.00 CNY"},
        {"role": "user", "content": "那和上个月比呢？"},
    ]
    result = await analyst_node(state)
    assert "100.00" in result["reply"]
    texts = [m.content for m in seen[0]]
    assert "本月饮食共 300.00 CNY" in texts
    assert "这个月饮食花了多少" in texts
    assert texts.index("本月饮食共 300.00 CNY") < texts.index("那和上个月比呢？")
    assert texts.count("那和上个月比呢？") == 1


async def test_context_passthrough_when_history_ends_with_assistant(monkeypatch, db):
    """No trailing duplicate to strip → history flows through unchanged."""
    final = AIMessage(content="好的。")
    seen = _scripted_llm(monkeypatch, [final])
    state = _state("帮我算 1+1")
    state["conversation_history"] = [
        {"role": "user", "content": "今天记了几笔"},
        {"role": "assistant", "content": "今天共 2 笔"},
    ]
    await analyst_node(state)
    texts = [m.content for m in seen[0]]
    assert texts == [
        seen[0][0].content,  # system prompt stays first
        "今天记了几笔",
        "今天共 2 笔",
        "帮我算 1+1",
    ]
