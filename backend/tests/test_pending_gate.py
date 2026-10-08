"""Pending-answer gate — the dedicated resume-relevance call.

P2: the router prompt is out of the resume business; this gate decides
whether a message during a pending window answers the question. Answers
resume the interrupted flow at its own intent (thin merge here, fat merge
in the extractor); unrelated messages fall through to fresh classification
with answers_pending=False so merge points drop stale hitl_data.
"""

import pytest
from unittest.mock import patch

pytestmark = pytest.mark.asyncio


class _FakeLLM:
    def __init__(self, payload: str):
        self.payload = payload

    async def ainvoke(self, messages):
        class _Resp:
            content = self.payload

        return _Resp()


def _patch_router(monkeypatch, payload: str):
    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm",
        lambda temperature=0.0: _FakeLLM(payload),
    )


def _base_state(**overrides) -> dict:
    base = {
        "text": "45", "user_id": 1, "current_ledger_id": 1,
        "current_ledger_name": "日常", "current_ledger_currency": "HKD",
        "conversation_history": [],
    }
    base.update(overrides)
    return base


async def test_gate_true_thin_merges_here(monkeypatch):
    """Thin pending intent: the gate itself outputs the merged data."""
    from app.agent.graphs import classifier

    _patch_router(monkeypatch,
        '{"answers": true, "intent": "create_account", '
        '"data": {"name": "招商银行", "type": "bank", "currency": "HKD"}}')
    out = await classifier.intent_classifier_node(_base_state(
        text="港币",
        pending_question="账户「招商银行」使用哪种货币？回复3位货币码",
        hitl_data={"name": "招商银行", "type": "bank"},
    ))
    assert out["intent"] == "create_account"
    assert out["preliminary_data"]["currency"] == "HKD"
    assert out["preliminary_data"]["name"] == "招商银行"
    assert out["answers_pending"] is True


async def test_gate_true_fat_uses_extractor(monkeypatch):
    """Fat pending intent: gate data is ignored, the extractor merges."""
    from app.agent.graphs import classifier

    calls = []

    async def _extractor_spy(intent, state):
        calls.append(intent)
        return {"amount": 45, "type": "expense", "account": "支付宝"}

    monkeypatch.setattr("app.agent.graphs.classifier.extract_slots", _extractor_spy)
    _patch_router(monkeypatch, '{"answers": true, "data": {"garbage": True}}')
    out = await classifier.intent_classifier_node(_base_state(
        intent="record_transaction",
        pending_question="这笔的金额是多少？",
        hitl_data={"type": "expense", "account": "支付宝"},
    ))
    assert calls == ["record_transaction"]
    assert out["intent"] == "record_transaction"
    assert out["preliminary_data"] == {"amount": 45, "type": "expense", "account": "支付宝"}
    assert out["answers_pending"] is True


async def test_gate_false_routes_fresh(monkeypatch):
    """Unrelated message: router runs and answers_pending comes out False."""
    from app.agent.graphs import classifier

    _patch_router(monkeypatch,
        '{"answers": false, "intent": "report_summary", "confidence": 0.9, '
        '"data": {"period": "month"}}')
    out = await classifier.intent_classifier_node(_base_state(
        text="先看看这个月花了多少",
        intent="record_transaction",
        pending_question="这笔的金额是多少？",
        hitl_data={"type": "expense"},
    ))
    assert out["intent"] == "report_summary"
    assert out["answers_pending"] is False
    assert out["preliminary_data"] == {"period": "month"}


async def test_gate_prompt_carries_thin_template():
    from app.agent.graphs.classifier import _pending_gate

    captured = {}

    class _CaptureLLM:
        async def ainvoke(self, messages):
            captured["system"] = messages[0]["content"]

            class _Resp:
                content = '{"answers": true, "data": {}}'

            return _Resp()

    with patch("app.agent.graphs.classifier.get_text_llm", lambda temperature=0.0: _CaptureLLM()):
        await _pending_gate(_base_state(
            intent="create_account",
            pending_question="账户用哪种货币？",
            hitl_data={"name": "汇丰"},
        ))

    assert "是否是对该追问的直接回答" in captured["system"]
    assert "create_account" in captured["system"]
    # thin template line is embedded as the merge schema, single-braced —
    # a double-braced echo would leak {{}} into extracted data
    assert '"currency"' in captured["system"]
    assert "{{" not in captured["system"]


async def test_gate_prompt_fat_intent_has_no_template():
    from app.agent.graphs.classifier import _pending_gate

    captured = {}

    class _CaptureLLM:
        async def ainvoke(self, messages):
            captured["system"] = messages[0]["content"]

            class _Resp:
                content = '{"answers": true, "data": {}}'

            return _Resp()

    with patch("app.agent.graphs.classifier.get_text_llm", lambda temperature=0.0: _CaptureLLM()):
        await _pending_gate(_base_state(
            intent="record_transaction",
            pending_question="金额多少？",
            hitl_data={},
        ))

    assert "无字段模板" in captured["system"]
