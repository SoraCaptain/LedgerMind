"""Slice-3 (I18N_DESIGN.md pins 3+5): free-text reply language rules and
input-robustness prompt lines.

Delivered behavior locked here:
- ANALYST_SYSTEM's reply-language line is parameterized per turn: en →
  "Reply in English"; zh + Traditional-script message → Traditional; zh
  otherwise → Simplified (fold_script detection is compare-only);
- every routing/extraction prompt (INTENT_PROMPT, pending gate, the five
  fat-intent extractors, both family dispatch prompts) carries an
  input-robustness line and still renders through .format() (the {{}}
  escape contract — unescaped JSON braces raise at runtime);
- the analyst terminal replies come from the i18n catalog (EN turn → EN).
"""

import pytest

from langchain_core.messages import AIMessage

from app.agent.graphs.classifier import INTENT_PROMPT, _PENDING_GATE_PROMPT
from app.agent.graphs.extractors import (
    _BUDGET_DISPATCH_PROMPT,
    _MANAGE_DISPATCH_PROMPT,
    _PROMPTS,
)
from app.agent.graphs.nodes.analyst import (
    ANALYST_SYSTEM,
    _language_rule,
    analyst_node,
)
from app.agent.i18n import EN


# ── pin 3: analyst reply-language rule ─────────────────────────────────────

def test_language_rule_en():
    assert "English" in _language_rule("en", "随便什么中文文本")


def test_language_rule_zh_traditional_follows_user_script():
    assert "繁体" in _language_rule("zh", "這個月和上個月哪個分類花得多")
    # mixed script still counts as Traditional-input when any fold differs
    assert "繁体" in _language_rule("zh", "看看現金餘額")


def test_language_rule_zh_simplified_default():
    assert "简体" in _language_rule("zh", "这个月和上个月哪个分类花得多")
    assert "简体" in _language_rule("zh", "how much did I spend")  # zh header


@pytest.mark.asyncio
async def test_analyst_system_prompt_carries_turn_language():
    """The system message the LLM receives carries the turn's language rule
    (scripted LLM records every prompt batch)."""
    from unittest.mock import patch

    def _state(text, reply_lang):
        return {"text": text, "user_id": 1, "current_ledger_id": 1,
                "conversation_history": [], "reply_lang": reply_lang}

    async def _system_for(state):
        seen: list = []

        class _Bound:
            async def ainvoke(self, messages):
                seen.append(messages)
                return AIMessage(content="ok, no numbers")

        class _Fake:
            def bind_tools(self, tools):
                return _Bound()

        with patch("app.agent.graphs.nodes.analyst.get_text_llm",
                   lambda temperature=0.0: _Fake()):
            await analyst_node(state)
        return seen[0][0].content

    assert "Reply in English" in await _system_for(_state("any question", "en"))
    assert "繁体" in await _system_for(_state("這個月花費如何", "zh"))
    assert "简体" in await _system_for(_state("这个月花费如何", "zh"))


@pytest.mark.asyncio
async def test_analyst_stall_reply_localized():
    """Terminal analyst replies render from the catalog: an EN turn that
    stalls (identical repeated tool calls) answers in English."""
    from unittest.mock import patch

    call = {"name": "calculator_tool", "args": {"expression": "1+1"}, "id": "c1"}
    r1 = AIMessage(content="", tool_calls=[call])
    r2 = AIMessage(content="", tool_calls=[dict(call)])  # exact repeat → stall

    class _Bound:
        def __init__(self):
            self.n = 0

        async def ainvoke(self, messages):
            self.n += 1
            return [r1, r2][self.n - 1]

    class _Fake:
        def bind_tools(self, tools):
            return _Bound()

    with patch("app.agent.graphs.nodes.analyst.get_text_llm",
               lambda temperature=0.0: _Fake()):
        result = await analyst_node({
            "text": "compare my months", "user_id": 1, "current_ledger_id": 1,
            "conversation_history": [], "reply_lang": "en"})
    assert result["reply"] == EN["analyst.stall"]
    assert result["reply"]  # EN twin is non-empty (parity test locks both)


# ── pin 5: input-robustness lines + .format() escape contract ──────────────

ROBUSTNESS_PROMPTS = {
    "intent": INTENT_PROMPT,
    "gate": _PENDING_GATE_PROMPT,
    "manage_dispatch": _MANAGE_DISPATCH_PROMPT,
    "budget_dispatch": _BUDGET_DISPATCH_PROMPT,
    **_PROMPTS,
}

FORMAT_KWARGS = {
    "intent": dict(attachment_note=""),
    # _gate_hitl_json / template payloads are strings at format time
    "gate": dict(),
    "manage_dispatch": dict(members=""),
    "budget_dispatch": dict(members=""),
}


class _FillAll(dict):
    """format_map source answering any placeholder with "" — unescaped
    literal braces surface as ValueError here (a lone brace or a mangled
    format spec), the「处理错误: '"xxx"'」signature at runtime."""

    def __missing__(self, key):
        return ""


def test_every_prompt_has_input_robustness_line():
    for name, p in ROBUSTNESS_PROMPTS.items():
        assert "繁体" in p and "英文" in p, f"{name} lacks the robustness line"


def test_every_prompt_still_formats():
    for name, p in ROBUSTNESS_PROMPTS.items():
        p.format_map(_FillAll(FORMAT_KWARGS.get(name, {
            "today": "", "weekday_cn": "", "ledger_name": "", "ledger_currency": "",
            "known_entities": "", "habit_context": "", "history": "",
            "resume_context": "", **FORMAT_KWARGS.get(name, {}),
        })))
    ANALYST_SYSTEM.format_map(_FillAll({"today": "", "lang_rule": ""}))
