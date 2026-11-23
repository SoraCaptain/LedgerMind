"""Intent routing node — LLM picks the intent; slot rules live in extractors.py.

Fat intents (EXTRACTED_INTENTS) get their preliminary_data from a focused
per-intent extractor prompt; the router prompt carries no slot rules for them.
"""

import json
import re
from datetime import datetime

from app.agent.graphs.extractors import (
    EXTRACTED_INTENTS,
    THIN_SLOT_TEMPLATES,
    dispatch_family,
    extract_slots,
    sanitize_budget_period,
    sanitize_date_fields,
)
from app.agent.graphs.utils import _compact_answer_separators, _safe_json
from app.agent.i18n import fold_script
from app.agent.local_models import get_text_llm
from app.agent.state import LedgerGraphState

# Intents a photo-accompanied text must NOT become — forced to parse_receipt
# both before dispatch (router output) and after (a manage family resolving
# to one of these); budget members were never in the historical list.
_PHOTO_FORCED_RECEIPT_INTENTS = (
    "record_transaction", "query_accounts", "query_transactions",
    "switch_ledger", "adjust_balance", "update_account",
    "update_or_delete_transaction", "create_account",
)

# Short answers that mean "option N / yes / no" for a pending menu question —
# never free-form content the classifier should interpret on its own.
# Membership is checked on the FOLDED text: 「確認」≡「确认」hits the
# zero-LLM resume path (pin 6).
_MENU_ANSWERS = {
    "1", "2", "3", "4", "①", "②", "③", "④",
    "yes", "y", "no", "n", "是", "否", "好", "确认", "取消", "算了", "ok",
    "confirm", "cancel",
}

# whole-word answers to import rounds (navigation, confirmations, shortcuts)
_STATEMENT_ANSWER_WORDS = frozenset({
    "继续", "停", "停止", "到此为止", "结束", "忽略", "忽略本次", "全部补记",
    "全部跳过", "都跳过", "全部忽略", "都忽略", "都不映射", "跳过", "按月",
    "按季度", "用", "不用", "新建",
    # import report paging words; the 第N页 form is matched by the token
    # regex below, not by this set
    "下页", "下一页", "上页", "上一页", "首页", "末页", "尾页", "本页全补",
})
# token shapes the import rounds parse deterministically: 序号/区间/N=答案/
# 改A/删B/填C/补YYYY-MM/bare latin-or-digit words (passwords, card numbers,
# English account names). _statement_answer_shaped FOLDS the text before
# matching, so Traditional input (第N頁/刪B/補2026-03) hits these classes via
# its folded form — the classes themselves stay simplified-canonical.
_STATEMENT_ANSWER_TOKEN_RE = re.compile(
    r"^(?:\d+(?:[-－–—~～〜至到]\d+)?(?:[=＝:：].+)?"
    r"|第\d+页"
    r"|[改删转][A-Z]+|填[A-Z]+|补\d{4}-\d{2}"
    r"|[A-Za-z][A-Za-z0-9_-]*|\d+)$")


# known multi-word EN phrases meaning the same as whole-word answers (pin 4)
# — matched on the folded, lowercased whole text BEFORE the all-latin guard
# (which exists to keep latin prose on the gate path)
# ("all on this page" is deliberately absent: the action grammar has no page
# range for it — it would execute as GLOBAL all; it stays on the gate path)
_STATEMENT_EN_PHRASES = frozenset({
    "next page", "previous page", "prev page", "first page", "last page",
    "skip all", "ignore all",
})


def _statement_answer_shaped(text: str) -> bool:
    """Every token matches the import grammar or its whole-word answers —
    the zero-LLM resume bypass may fire. Any prose token fails and the
    message goes to the pending gate instead. Folding happens INSIDE this
    check only — the caller's original text is never rewritten."""
    text = fold_script((text or "").strip())
    if text.lower() in _STATEMENT_EN_PHRASES:
        return True
    toks = [t for t in re.split(r"[\s,，、;；]+",
                                 _compact_answer_separators(text)) if t]
    if not toks:
        return False
    if len(toks) > 1 and all(re.fullmatch(r"[A-Za-z]+", t) for t in toks):
        return False   # multi-word latin prose — let the gate judge
    return all(t in _MENU_ANSWERS or t in _STATEMENT_ANSWER_WORDS
               or _STATEMENT_ANSWER_TOKEN_RE.match(t) for t in toks)

INTENT_PROMPT = """你是 LedgerMind 记账助手的意图路由模块。只从下列意图中选一个；不抽取任何字段，data 恒为 {{}}。
今天是 {today}（今天为星期{weekday_cn}），账本 {ledger_name} ({ledger_currency})，对话历史 {history}
用户画像：{profile_context}
{attachment_note}
意图清单：
record_transaction：记一笔账（支出/收入/转账/补记，无论信息全不全；「自动/定时/周期记账」不属此意图，走 scheduled_txn）
query_transactions：看交易明细列表、某分类/某账户包括哪些；「最高/最低/最大/最少/最贵的N笔/哪笔」要列举具体交易的也是本意图
report_summary：当前时段汇总（今天/本周/本月/今年花了多少、收支如何）；「换成X币统计/看看」属此意图
report_period：过去或特定时段的报告（上个月的报告/9月账单/2025年/某起止区间）；「9月账单」是本意图不是对账
analysis：需要对比/趋势/预测/找规律/组合计算的问题；单纯「本月花多少」不算；统计口径问题（是否包括X账户/X算进去了吗）也在此；「最高的N笔」是列举明细不是分析，属 query_transactions
update_or_delete_transaction：修改/删除某笔交易（退款/退货/冲正是【记】一笔新账不足修改——那走 record_transaction，即使用了 #序号 指代原交易；代购垫付的「剩下的他不会给了/认赔/当坏账/重开」是改那笔交易的字段，走本意图不是记新账）
parse_receipt：用户发送了图片（小票/截图/拍照记账）
parse_statement：用户发送月结单 PDF 或账单/账本导出文件（CSV/Excel，如微信账单、其他记账 app 导出），或明确要求对账/核对账单/核对月结单/导入账本
scheduled_txn：定时/自动/周期记账规则的管理——新建（「每月15号自动记一笔3500的房租」「每周自动记50地铁」）、查看/罗列/有哪些、修改（改金额/改周期）、删除/取消（「停掉那个自动记账」）。触发词：定时/自动记/每隔/循环记账。它不是当场记一笔（record_transaction），也不是预算限额（budget）
budget：预算相关（设置预算/预算建议规划/预算执行情况）
manage：账户·账本·分类·货币·汇率·账户余额的管理操作——建立、修改、删除、查询、切换账本。「余额改成X/余额加X/调低/账户【余额】少了X」是调余额属此意图；「八达通充了200/花了X」是记账不是管理；「换成X币统计」是报表不是管理
help：闲聊/无关/无法理解

输入可能是简体中文、繁体中文或英文：按语义判断意图，字形或语言变体不改变判断（如 how much did I spend this month=report_summary、top 3 expenses=query_transactions、create a ledger=create_ledger、确认/yes/OK 均可为对追问的回答）。

省略式追问：用户消息本身信息不全（如「那上周呢」「再来10笔」「第3笔改成餐饮」「饮食呢」）且对话历史里有上一条 assistant 回答时，按对该回答的追问理解并选意图：
- 同维度换时段/换范围/换币种 → report_summary 或 report_period 或 query_transactions
- 「第N笔」「那一笔」指上一条交易列表回复的第 N 条 → update_or_delete_transaction
- 追问细分/为什么/对比/趋势，或上轮统计/报告的口径与范围（统计是否包括X账户/X算进去了吗/怎么没算X）→ analysis，由分析节点查证后回答，不要改成明细列举；只看某分类/账户的明细列表（「X包括哪些」「X有哪些」）→ query_transactions
对话历史为空或消息信息完整时按消息本身独立分类。

若无法明确判断意图，confidence 应 < 0.5，intent 填 help。

严格 JSON：{{"intent":"<意图名>","confidence":0.0~1.0,"data":{{}}}}"""




_PENDING_GATE_PROMPT = """你是追问应答判定模块。系统正在等待用户回答上一条追问：「{question}」
此前已提取的字段：{hitl_data}
{options_note}挂起的意图：{intent}（为空时根据追问内容判断，如问金额/账户→记账类，问货币码且提到账户名→create_account）
该意图的 data 字段模板：{template}
判断用户本条消息是否是对该追问的直接回答：
- 是（给出追问要的信息、确认、或选项答复）→ answers=true，intent 必须填挂起意图（不得按消息本身重新分类），输出合并后的完整 data（保留此前字段，补入本条新信息；模板为空则 data 为 {{}}）
- 否（新话题：查询/报告/记账以外的请求，或与追问无关的任何内容）→ answers=false，data 为 {{}}
常见误判提醒：「先看看花了多少」「帮我查…」「记一笔…」这类完整的新请求不是回答，即使其中出现数字。
用户回答可能是繁体中文或英文（「確認」=确认、yes=是、the first one=第1个）——语义等价即算回答，不要因字形或语言变体判 answers=false。
严格 JSON：{{"answers":true,"intent":"","data":{{}}}}"""


_GATE_CTX_FULL_MAX = 2000   # at/below this the payload rides through untouched
_GATE_CTX_BUDGET = 2500      # hard cap after shrinking


def _gate_hitl_json(data) -> str:
    """hitl_data for the gate prompt, bounded. The gate judges relevance
    (and merges thin-intent slots) — it never needs the full parked payload:
    a 97-entry import block serializes to ~54KB / ~18k tokens of prefill.
    Small payloads pass through byte-identical so thin-intent merges keep
    exact values; big ones shrink to keys, counts and a few samples."""
    s = json.dumps(data or {}, ensure_ascii=False, default=str)
    if len(s) <= _GATE_CTX_FULL_MAX:
        return s

    def shrink(node):
        if isinstance(node, dict):
            return {str(k): shrink(v) for k, v in list(node.items())[:40]}
        if isinstance(node, (list, tuple)):
            head = [shrink(v) for v in node[:3]]
            return head + [f"…共 {len(node)} 项"] if len(node) > 3 else head
        if isinstance(node, str) and len(node) > 120:
            return node[:120] + "…"
        return node

    s = json.dumps(shrink(data), ensure_ascii=False, default=str)
    return s[:_GATE_CTX_BUDGET] + ("…（已截断）" if len(s) > _GATE_CTX_BUDGET else "")


def _gate_options_note(options) -> str:
    """One prompt line telling the gate which quick-option values the
    pending question offered. Without it the gate cannot know "#279" is a
    value IT suggested, and a bare value can flip to answers=false; the
    router's bare-#id rule would then reroute it to update_or_delete."""
    vals = "、".join(
        str(o.get("value"))
        for o in (options or [])
        if isinstance(o, dict) and o.get("value") is not None
    )
    if not vals:
        return ""
    return (
        f"该追问带快捷选项，取值：{vals}。"
        "用户消息等于其中一个取值，或明确选择其中一项（如「第1个」「就要那笔」），"
        "都是对该追问的直接回答（answers=true）。\n"
    )


async def _pending_gate(state: LedgerGraphState) -> dict:
    """Small dedicated relevance call: does this message answer the pending
    question? Thin intents get their merge done here too (schema from
    THIN_SLOT_TEMPLATES); fat intents merge later in their extractor."""
    intent = state.get("intent") or ""
    template = THIN_SLOT_TEMPLATES.get(intent, "")
    # unescape the {{format escapes}} — values are stored escaped for the
    # router prompt's .format(); as a format ARG here they would render
    # double-braced, and a model echoing the schema would leak {{}} into data
    if template:
        template = template.replace("{{", "{").replace("}}", "}")
    prompt = _PENDING_GATE_PROMPT.format(
        question=(state.get("pending_question") or "").strip(),
        hitl_data=_gate_hitl_json(state.get("hitl_data")),
        options_note=_gate_options_note(state.get("pending_options")),
        intent=intent or "（空）",
        template=template or "（无字段模板，data 输出 {}）",
    )
    resp = await get_text_llm(temperature=0.0).ainvoke([
        {"role": "system", "content": prompt},
        {"role": "user", "content": state.get("text") or ""},
    ])
    return _safe_json(resp.content)


async def intent_classifier_node(state: LedgerGraphState) -> dict:
    # An attached image with no accompanying text is unambiguous — route
    # straight to the receipt flow without burning an LLM call. (Regression:
    # image_path lived in state but the classifier only saw the empty text,
    # classified it as help, and OCR never ran.)
    if state.get("image_path") and not (state.get("text") or "").strip():
        return {"intent": "parse_receipt", "intent_confidence": 1.0, "preliminary_data": {}}

    # A statement PDF with no accompanying text is unambiguous too
    if state.get("file_path") and not (state.get("text") or "").strip():
        return {"intent": "parse_statement", "intent_confidence": 1.0, "preliminary_data": {}}

    # Statement-flow answers shaped like the grammar (序号/区间/N=答案/改A/
    # 填C/补YYYY-MM/继续/停/确认…) carry no classifiable meaning — always
    # hand them back to the asking node; the node rejects unparseable
    # answers instead of hijacking new topics. Prose does NOT match the
    # grammar: it falls through to the pending gate so side requests
    # (「把八达通w合并到八达通」) detour with the walk parked (P2a), and
    # free-text answers (「除了1都跳过」) resume via the gate's merge path.
    if (state.get("pending_question") or "").strip() and state.get("intent") == "parse_statement" \
            and _statement_answer_shaped(state.get("text") or ""):
        return {
            "intent": "parse_statement",
            "intent_confidence": 1.0,
            "answers_pending": True,
            "preliminary_data": state.get("preliminary_data") or {},
        }

    # Menu-style answers (①②③/1/2/3/yes/no…) to a pending question go back
    # to the node that ASKED the question. The free-form classifier keeps
    # re-routing them by surface meaning (「3」 after a "③ 切到其他账本"
    # menu → switch_ledger), hijacking and dropping the pending flow.
    if (
        fold_script((state.get("text") or "").strip()).lower() in _MENU_ANSWERS
        and (state.get("pending_question") or "").strip()
    ):
        return {
            "intent": state.get("intent") or "record_transaction",
            "intent_confidence": 1.0,
            "preliminary_data": state.get("preliminary_data") or {},
        }

    # The switch-ledger CHOICE round answers with a LEDGER NAME — which the
    # classifier re-reads as a standalone switch_ledger intent, switching the
    # ledger but DROPPING the pending transaction. The record node parses the
    # name itself; route back deterministically.
    if (
        (state.get("pending_question") or "").strip()
        and (state.get("preliminary_data") or {}).get("user_choice") == "switch_ledger"
    ):
        return {
            "intent": state.get("intent") or "record_transaction",
            "intent_confidence": 1.0,
            "preliminary_data": state.get("preliminary_data") or {},
        }

    pending_question = (state.get("pending_question") or "").strip()

    # Refund/proxy candidate-pick rounds answer with a #id — the question's
    # own text dictates that shape（「回复序号（如 #12）」）and the option
    # values are #ids. A bare #id means "that transaction" under every
    # reading while this question is open, so resume deterministically — the
    # gate can't see the options and is a coin flip on bare #ids, and a false
    # verdict falls into the router's bare-#id rule → update_or_delete.
    # The refund lump target-set round answers with a #id LIST ("#12 #15",
    # separators 空格/，/、/和 — AA_REPAY §3.3): same deterministic resume.
    if (
        pending_question
        and re.fullmatch(r"#\d+(?:[ \t,，、和]+#\d+)*", (state.get("text") or "").strip() or "")
        and (
            (state.get("hitl_data") or {}).get("user_choice") in (
                "refund_pick", "proxy_pick", "scheduled_pick", "refund_settle_targets")
            or (state.get("preliminary_data") or {}).get("user_choice") in (
                "refund_pick", "proxy_pick", "scheduled_pick", "refund_settle_targets")
        )
    ):
        return {
            "intent": state.get("intent") or "record_transaction",
            "intent_confidence": 1.0,
            "preliminary_data": state.get("preliminary_data") or {},
            "answers_pending": True,
        }

    # Pending-answer gate: a small dedicated call decides whether this message
    # answers the pending question — the router prompt is out of the resume
    # business entirely. An answer resumes the interrupted flow at its own
    # intent; an unrelated message falls through to fresh classification and
    # the False flag tells every merge point to drop the stale hitl_data.
    if pending_question:
        gp = await _pending_gate(state)
        if gp.get("answers", gp.get("answers_pending", True)):
            intent = state.get("intent") or gp.get("intent") or "record_transaction"
            if intent in EXTRACTED_INTENTS:
                data = await extract_slots(intent, state)
            else:
                data = gp.get("data") if isinstance(gp.get("data"), dict) else {}
            return {
                "intent": intent,
                "intent_confidence": 1.0,
                "preliminary_data": data or {},
                "answers_pending": True,
            }

    llm = get_text_llm(temperature=0.0)
    history = json.dumps(state.get("conversation_history", [])[-6:], ensure_ascii=False)
    attachment_note = ""
    # text + statement PDF: the note is supplementary (account hint) — the
    # file itself always means reconcile (deterministic override below)
    if state.get("file_path"):
        attachment_note = "注意：用户本条消息附带了一份月结单 PDF 文件，附言仅作账户提示。intent 必须是 parse_statement。\n"
    elif state.get("image_path"):
        # text + image: recording-flavored text means "record THIS receipt" —
        # parse_receipt (amount from OCR), not record_transaction
        attachment_note = "注意：用户本条消息附带了一张图片。只要文本是记账/记录/金额/消费类含义（如「记账」「午餐」「日元旅游」），intent 必须是 parse_receipt——金额等字段从图片提取，不向用户追问金额。除非文本明确表达了其他意图（如查询、改账本），才选其他 intent。\n"
    prompt = INTENT_PROMPT.format(
        today=datetime.now().strftime("%Y-%m-%d"),
        weekday_cn="一二三四五六日"[datetime.now().weekday()],
        ledger_name=state.get("current_ledger_name", ""),
        ledger_currency=state.get("current_ledger_currency", "HKD"),
        history=history,
        profile_context=state.get("profile_context") or "无",
        attachment_note=attachment_note,
    )
    resp = await llm.ainvoke([
        {"role": "system", "content": prompt},
        {"role": "user", "content": state["text"]},
    ])
    p = _safe_json(resp.content)
    confidence = p.get("confidence", 0.0)
    intent = p.get("intent", "help")
    data = p.get("data") or {}

    # Attachment overrides BEFORE the confidence gate — a decisive file must
    # survive a hedging router JSON (online models rate correct answers 0.3).
    if state.get("file_path") and intent != "parse_statement":
        intent = "parse_statement"
        data = {}
    elif state.get("image_path") and intent in _PHOTO_FORCED_RECEIPT_INTENTS:
        intent = "parse_receipt"
        data = {}

    if confidence < 0.4 and intent not in ("parse_statement", "parse_receipt"):
        return {
            "intent": "help",
            "intent_confidence": confidence,
            "answers_pending": not pending_question,
            "reply": "抱歉我没太理解，能换个说法吗？你是要：\n💸 记账\n🔍 查账\n📊 报告\n💰 预算\n🔄 更新/删除",
        }

    # Fat-intent slots come from the per-intent extractor. The skip when the
    # router already produced usable data is the unit-test seam: canned router
    # payloads inject slots directly, so no second LLM call fires. The router
    # sometimes leaks slots against its instructions — all-null leaks count as
    # empty; anything usable is kept but deterministic date rules sanitize it
    # (rule wins, never merged).
    # Coarse families resolve to a member intent here — the graph/routing
    # layer only ever sees member intents. Deterministic period rules still
    # sanitize budget members' YYYYMM.
    if intent in ("manage", "budget"):
        d = await dispatch_family(intent, state)
        intent = d["intent"]
        data = d["data"]
        if intent in ("budget_set", "budget_status"):
            sanitize_budget_period(state.get("text") or "", data)
        # replay the photo override — a member resolved from the manage family
        # carries the same photo-dropping risk the pre-dispatch check guards
        if state.get("image_path") and intent in _PHOTO_FORCED_RECEIPT_INTENTS:
            intent = "parse_receipt"
            data = {}
    elif intent in EXTRACTED_INTENTS:
        if data and any(v not in (None, "", {}, []) for v in data.values()):
            sanitize_date_fields(intent, state.get("text") or "", data)
        else:
            data = await extract_slots(intent, state)
    elif intent in ("budget_set", "budget_status") and data:
        sanitize_budget_period(state.get("text") or "", data)

    return {
        "intent": intent,
        "intent_confidence": confidence,
        "preliminary_data": data,
        # False only for an unrelated message during a pending window — the
        # flag tells merge points to drop stale hitl_data; True otherwise
        "answers_pending": not pending_question,
    }
