"""Analyst node — hand-rolled LLM tool-calling loop over read-only analysis
tools. langgraph 0.1.5 predates the built-in interrupt/Command loop style, so
this mirrors the manual HITL pattern: invoke → execute tool_calls → feed
ToolMessages back → repeat until a content-only answer or the round cap.

Security: user_id/ledger_id are injected server-side at dispatch (LLM-supplied
ids are overridden — the update_or_delete_node "identity goes last"
precedent), and only READONLY_ANALYSIS_TOOLS + calculator are ever bound, so
the LLM structurally cannot mutate anything.
"""

import json
from datetime import datetime
from typing import Any

import structlog
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.agent.config import settings as agent_settings
from app.agent.i18n import fold_script, lang_of, tr
from app.agent.local_models import get_text_llm
from app.agent.state import LedgerGraphState
from app.agent.tools.analysis_tools import READONLY_ANALYSIS_TOOLS
from app.agent.tools.utility_tools import calculator_tool

ANALYSIS_TOOLS = [*READONLY_ANALYSIS_TOOLS, calculator_tool]

logger = structlog.get_logger()

# An answer reporting numbers with zero tool calls is fabricated by
# definition — one corrective round, then refuse if the model doubles down.
# Reply language follows the system rule regardless of this nudge's script.
_UNGROUNDED_NUDGE = (
    "系统检查：你上一条回答没有调用任何工具，其中的金额、笔数、日期等数字没有数据来源，不可信。"
    "请用工具获取真实数据后重新回答；如果问题确实不需要数据，请直接说明，不要输出任何数字。"
    "（回复语言仍按系统提示的语言规则执行。）"
)


def _has_digits(text: str) -> bool:
    return any(ch.isdigit() for ch in text)

_TOOL_MAP = {t.name: t for t in ANALYSIS_TOOLS}


def _language_rule(reply_lang: str, user_text: str) -> str:
    """Free-text reply language for one analyst turn (I18N pin 3): en header
    → English; zh + Traditional-script message → Traditional (follow the
    user's script); otherwise Simplified. Traditional detection is
    compare-only — fold_script never rewrites the user's text."""
    if reply_lang == "en":
        return "Reply in English"
    if fold_script(user_text) != (user_text or ""):
        return "回答用繁体中文（跟随用户消息的繁体字形）"
    return "回答用简体中文"


ANALYST_SYSTEM = """你是 LedgerMind 记账助手的财务分析师，通过只读分析工具回答用户的分析类问题。今天是 {today}。

规则：
- 任何金额、笔数、预算、汇总数字必须来自工具调用结果；不调用工具就不得报任何统计数据
- 相对时间（本月/上个月/上上月）按上面的今天换算成 YYYYMM 再调工具
- user_id/ledger_id 由系统自动注入，绝不向用户索要，也绝不自己编造
- 对比/趋势/预测类问题先调工具拿数据（如 compare_periods、spend_forecast），再下结论
- 纯算术（AA 均摊、百分比、加总）用 calculator，不要心算
- {lang_rule}，金额保留 2 位小数并带货币码；结论直接、简短，先答案后细节
- 你只能分析，不能记账或修改任何数据；用户要记账时提醒直接说「记 XX 元」
- 数据不够就直说缺什么，不要猜
- 明细/列举类问题（「包括哪些」「有哪些消费」「那几笔是什么」）用 list_transactions_tool，每一条都必须来自它的返回；没有匹配就明说没有，绝不编造条目、日期或金额
- 口径/范围类问题（「统计是否包括X账户」「某笔算进去了吗」）用 list_transactions_tool 按账户/日期过滤查证后回答；off_book=true 的行属表外账户，不在报告/统计汇总里，要如实说明并列出其金额
- 对话历史只用于理解指代与省略（如「那上周」「第3笔」「为什么」）；历史里的数字不得作为答案来源——可能过期或来自旧账本，一切金额/笔数/汇总必须重新调工具获取"""


def _run_analysis_tool(tc: dict[str, Any], user_id, ledger_id) -> str:
    """Execute one LLM tool call with server-side identity. Returns the tool's
    JSON string (or an error JSON) — never raises into the loop."""
    tool = _TOOL_MAP.get(tc.get("name", ""))
    if tool is None:
        return json.dumps({"error": f"unknown tool {tc.get('name')!r}"}, ensure_ascii=False)
    try:
        args = dict(tc.get("args") or {})
        # identity ALWAYS wins over LLM-supplied values
        if "user_id" in tool.args:
            args["user_id"] = user_id
        if "ledger_id" in tool.args:
            args["ledger_id"] = ledger_id
        return tool.invoke(args)
    except Exception as e:
        return json.dumps({"error": str(e)})


def _call_key(tc: dict[str, Any]) -> tuple:
    """Canonical key for repeat detection — the LLM's own (name, args),
    pre identity-injection; identical calls return identical results."""
    return (tc.get("name"), json.dumps(tc.get("args") or {}, sort_keys=True, ensure_ascii=False))


def _context_messages(state: LedgerGraphState, k: int = 6) -> list:
    """Recent turns as chat messages, placed before the current text.

    The runtime appends the current user message to memory BEFORE assembling
    state, so the trailing entry duplicating state["text"] is stripped —
    otherwise the current question would reach the LLM twice."""
    history = list(state.get("conversation_history") or [])
    text = state.get("text") or ""
    if history and history[-1].get("role") == "user" and history[-1].get("content") == text:
        history = history[:-1]
    out: list = []
    for m in history[-k:]:
        content = (m.get("content") or "").strip()
        if not content:
            continue
        out.append(AIMessage(content=content) if m.get("role") == "assistant" else HumanMessage(content=content))
    return out


async def analyst_node(state: LedgerGraphState) -> dict:
    user_id = state.get("user_id")
    # an immediate follow-up to a report keeps that report's ledger scope
    # (state value exists only while fresh — see SessionMemory)
    ledger_id = (state.get("last_report_ledger") or {}).get("id") or state.get("current_ledger_id")
    llm = get_text_llm(temperature=0).bind_tools(ANALYSIS_TOOLS)
    lang = lang_of(state)
    system = ANALYST_SYSTEM.format(
        today=datetime.utcnow().strftime("%Y-%m-%d"),
        lang_rule=_language_rule(lang, state.get("text") or ""),
    )
    messages: list = [
        SystemMessage(content=system),
        *_context_messages(state),
        HumanMessage(content=state.get("text", "")),
    ]
    resp = None
    terminated: str | None = None
    nudged = False
    seen_calls: set[tuple] = set()
    for _ in range(agent_settings.analyst_max_tool_rounds):
        resp = await llm.ainvoke(messages)
        calls = getattr(resp, "tool_calls", None) or []
        if not calls:
            content = (getattr(resp, "content", "") or "").strip()
            if not seen_calls and not nudged and _has_digits(content):
                nudged = True
                logger.warning("analyst_ungrounded_numbers", user_id=user_id,
                               text=(state.get("text") or "")[:80])
                messages.append(resp)
                messages.append(HumanMessage(content=_UNGROUNDED_NUDGE))
                continue
            break
        keys = {_call_key(tc) for tc in calls}
        if keys <= seen_calls:
            # every call this round exactly repeats an earlier one — no new
            # data can arrive; stop instead of burning the remaining rounds
            terminated = "stall"
            break
        seen_calls |= keys
        messages.append(resp)
        for i, tc in enumerate(calls):
            messages.append(
                ToolMessage(content=_run_analysis_tool(tc, user_id, ledger_id),
                            # disambiguate parallel same-tool calls when the
                            # backend omitted ids — duplicate tool_call_ids
                            # are rejected by the next request
                            tool_call_id=tc.get("id") or f"{tc.get('name', 'tool')}-{i}")
            )
    else:
        terminated = "cap"
    if terminated == "stall":
        return {"reply": tr(lang, "analyst.stall")}
    if terminated == "cap":
        return {"reply": tr(lang, "analyst.cap")}
    reply = (getattr(resp, "content", "") or "").strip()
    if nudged and not seen_calls and _has_digits(reply):
        logger.warning("analyst_ungrounded_numbers_refused", user_id=user_id)
        return {"reply": tr(lang, "analyst.refuse_ungrounded")}
    return {"reply": reply or tr(lang, "analyst.no_result")}
