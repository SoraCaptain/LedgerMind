"""Follow-up (省略式追问) prompt regression — the classifier must be told how
to resolve elliptical follow-ups against the last assistant reply: field
inheritance, listing-row #id resolution, and drill-down → analysis routing.
Without the prompt block, non-HITL intents answer-and-end and follow-ups fall
back to fresh classification with rigid per-intent schemas."""

import pytest

pytestmark = pytest.mark.asyncio

from tests.conftest import TEST_USER_ID

CANNED = (
    '{"intent": "analysis", "confidence": 0.9, "data": {}, '
    '"detected_currency": null, "currency_mismatch": false}'
)


async def test_classifier_prompt_contains_followup_rules(monkeypatch, db):
    from app.agent.graphs import classifier
    from app.agent.graphs.extractors import _QUERY_TX, _UPDATE_DELETE

    captured = {}

    class _FakeLLM:
        async def ainvoke(self, messages):
            captured["system"] = messages[0]["content"]

            class _Resp:
                content = CANNED

            return _Resp()

    monkeypatch.setattr(
        "app.agent.graphs.classifier.get_text_llm", lambda temperature=0.0: _FakeLLM()
    )

    await classifier.intent_classifier_node({
        "text": "那和上个月比呢？",
        "user_id": TEST_USER_ID,
        "current_ledger_id": 1,
        "current_ledger_name": "TestLedger",
        "current_ledger_currency": "CNY",
        "conversation_history": [
            {"role": "user", "content": "这个月饮食花了多少"},
            {"role": "assistant", "content": "本月饮食共 300.00 CNY"},
            {"role": "user", "content": "那和上个月比呢？"},
        ],
    })

    # Router keeps the intent-selection half of the follow-up rules
    system = captured["system"]
    assert "省略式追问" in system
    assert "第N笔" in system
    assert "追问细分/为什么/对比/趋势，或上轮统计/报告的口径与范围" in system
    assert "→ analysis，由分析节点查证后回答" in system
    assert "只看某分类/账户的明细列表（「X包括哪些」「X有哪些」）→ query_transactions" in system
    # Field-inheritance half lives in the per-intent extractors now
    assert '"target_ledger"' in _QUERY_TX
    assert "继承该报告的账本名" in _QUERY_TX
    assert '"account"' in _QUERY_TX  # 账户明细追问（「日本旅游账户的支出」）可过滤
    assert "#编号" in _UPDATE_DELETE and '"tx_id"' in _UPDATE_DELETE
    # scope/meta questions about the last report route to analysis, not listing
    assert "统计是否包括X账户" in system
    assert "由分析节点查证后回答" in system
    # resume rules moved out of the router: the pending gate owns them and
    # runs BEFORE the router; the router prompt carries no resume framing
    from app.agent.graphs.classifier import _PENDING_GATE_PROMPT
    assert "是否是对该追问的直接回答" in _PENDING_GATE_PROMPT
    assert "answers_pending" not in system
    # the rule must coexist with the fallback instruction it precedes
    assert system.index("省略式追问") < system.index("若无法明确判断意图")
