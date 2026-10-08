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
    from app.agent.graphs.classifier import intent_classifier_node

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

    await intent_classifier_node({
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

    system = captured["system"]
    assert "省略式追问" in system
    assert "继承其 data 中用户本轮未提及的字段" in system
    assert "#编号" in system and "tx_id" in system
    assert "intent=analysis" in system
    # follow-ups must inherit the ledger the previous report ran on
    intent2 = system.split("2. query_transactions")[1].split("3. report_summary")[0]
    assert '"target_ledger"' in intent2
    assert '"account"' in intent2  # 账户明细追问（「日本旅游账户的支出」）可过滤
    assert "display_currency/target_ledger 等" in system
    assert "继承上一轮报告的 target_ledger" in system
    # scope/meta questions about the last report route to analysis, not listing
    assert "统计是否包括X账户" in system
    assert "intent=analysis（由分析节点查证后回答" in system
    # during a HITL window the resume rules take precedence over inheritance
    assert "存在待回答的追问" in system
    # the rule must coexist with the fallback instruction it precedes
    assert system.index("省略式追问") < system.index("若无法明确判断意图")
