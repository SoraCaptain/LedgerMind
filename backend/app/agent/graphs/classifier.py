"""Intent routing node — LLM picks the intent; slot rules live in extractors.py.

Fat intents (EXTRACTED_INTENTS) get their preliminary_data from a focused
per-intent extractor prompt; the router prompt carries no slot rules for them.
"""

import json
from datetime import datetime

from app.agent.graphs.extractors import (
    EXTRACTED_INTENTS,
    extract_slots,
    sanitize_budget_period,
    sanitize_date_fields,
)
from app.agent.graphs.utils import _safe_json
from app.agent.local_models import get_text_llm
from app.agent.state import LedgerGraphState

# Short answers that mean "option N / yes / no" for a pending menu question —
# never free-form content the classifier should interpret on its own
_MENU_ANSWERS = {
    "1", "2", "3", "4", "①", "②", "③", "④",
    "yes", "y", "no", "n", "是", "否", "好", "确认", "取消", "算了", "ok",
}

INTENT_PROMPT = """你是 LedgerMind 记账助手的意图路由模块。只选意图，不抽取意图 1-4/8 的字段（它们由后续模块处理，data 必须为 {{}}）。
今天是 {today}（今天为星期{weekday_cn}），账本 {ledger_name} ({ledger_currency})，对话历史 {history}
用户画像：{profile_context}
{attachment_note}
意图清单：
1 record_transaction：记一笔账（支出/收入/转账/补记，无论信息全不全）
2 query_transactions：看交易明细列表、某分类包括哪些
3 report_summary：当前时段汇总（今天/本周/本月/今年花了多少、收支如何）
4 report_period：过去或特定时段的报告（上个月的报告/9月账单/2025年/某起止区间）；「9月账单」是本意图不是对账
5 budget_set：设置预算
6 budget_advice：预算建议/规划
7 budget_status：预算执行情况/还剩多少
8 update_or_delete_transaction：修改/删除某笔交易
9 analysis：需要对比/趋势/预测/找规律/组合计算的问题；单纯「本月花多少」不算
10 parse_receipt：用户发送了图片（小票/截图/拍照记账）
11 parse_statement：用户发送月结单 PDF，或明确要求对账/核对账单/核对月结单
12 create_ledger：新建账本
13 update_ledger：账本改名（货币不可改）
14 delete_ledger：删除整本账本（高危，区别于删单笔交易）
15 switch_ledger：切换当前账本（「换到/切到某账本」；「换成X币统计/看看」是报表展示不是切换）
16 query_ledger_currency：查询某账本用什么货币
17 create_account：新建账户
18 update_account：修改账户属性（货币/改名/类型/卡号/表外状态）
19 delete_account：删除账户（高危，区别于删账本/删交易）
20 query_accounts：查询账户列表/可添加类型/某账户余额
21 manage_categories：分类的新建/列表
22 add_currency：添加货币
23 exchange_rate_query：汇率查询
24 adjust_balance：调整/设置账户余额（「余额改成X」set；「余额加X/少了X/调低」add）
25 help：闲聊/无关/无法理解

意图 5-7、12-24 的 data 字段（仅在用户明确提到时填，相对月份按今天换算成 YYYYMM）：
{thin_templates}

省略式追问：用户消息本身信息不全（如「那上周呢」「再来10笔」「第3笔改成餐饮」「饮食呢」）且对话历史里有上一条 assistant 回答时，按对该回答的追问理解并选意图：
- 同维度换时段/换范围/换币种/换账本 → 对应 3/4/2
- 「第N笔」「那一笔」指上一条交易列表回复的第 N 条 → 8
- 追问细分/为什么/对比/趋势，或上轮统计/报告的口径与范围（统计是否包括X账户/X算进去了吗/怎么没算X）→ 9，由分析节点查证后回答，不要改成明细列举；只看某分类/账户的明细列表（「X包括哪些」「X有哪些」）→ 2
对话历史为空或消息信息完整时按消息本身独立分类。

若无法明确判断意图，confidence 应 < 0.5，intent 填 help。

严格 JSON：{{"intent":"<意图>","confidence":0.0~1.0,"data":{{}}}}"""


# Thin-intent slot templates — single source for the router prompt block and
# the pending gate's merge schema. Values keep {{format escapes}} because they
# flow through INTENT_PROMPT.format().
THIN_SLOT_TEMPLATES = {
    "budget_set": '5 {{"period":"YYYYMM","total_limit":10000,"per_category_limits":{{"饮食":5000}}}}',
    "budget_advice": '6 {{"total_limit":10000}}',
    "budget_status": '7 {{"period":"YYYYMM"}}',
    "create_ledger": '12 {{"name":"账本名","currency":"3位货币码"}}（日元JPY 港币HKD 美元USD 人民币CNY 欧元EUR 英镑GBP）',
    "update_ledger": '13 {{"target_name":"原账本名","new_name":"新账本名"}}',
    "delete_ledger": '14 {{"target_name":"账本名"}}',
    "switch_ledger": '15 {{"target_name":"账本名或货币别名","target_currency":"点名货币时填3位码，如「换到欧元那本」→EUR"}}',
    "query_ledger_currency": '16 {{"target_name":"账本名，未指名留空=当前账本"}}',
    "create_account": '17 {{"name":"","type":"bank|alipay|wechat|cash|credit_card|debit_card|savings_card|investment|other","currency":"未说明必须留空","number":"卡号/账号，如123-456789-001"}}',
    "update_account": '18 {{"name":"","updates":{{"currency":"","name":"","type":"","number":"","off_book":true或false}}}}（off_book 说法：表外/非个人账户/公司的钱/公账/代付/报销账户；说个人账户/我自己的则 false）',
    "delete_account": '19 {{"name":"账户名"}}',
    "query_accounts": '20 {{"action":"list|types|balance","account":"","type":"","name_contains":"","min_balance":null,"max_balance":null}}（balance=查某账户余额；list 可按 type 过滤：银行bank 信用卡credit_card 支付宝alipay 微信wechat 现金cash 投资investment）',
    "manage_categories": '21 {{"action":"create|list","name":"","type":"expense|income|transfer"}}',
    "add_currency": '22 {{"code":"3位货币码","name":""}}',
    "exchange_rate_query": '23 {{"from_currency":"","to_currency":""}}',
    "adjust_balance": '24 {{"account":"账户名","mode":"set|add","amount":数字,"reason":"原因，用户没提就不要编"}}（说改成/设为→set；加/调高→amount正数；减/少了/调低→amount负数）',
}

INTENT_PROMPT = INTENT_PROMPT.replace("{thin_templates}", "\n".join(THIN_SLOT_TEMPLATES.values()))


_PENDING_GATE_PROMPT = """你是追问应答判定模块。系统正在等待用户回答上一条追问：「{question}」
此前已提取的字段：{hitl_data}
挂起的意图：{intent}（为空时根据追问内容判断，如问金额/账户→记账类，问货币码且提到账户名→create_account）
该意图的 data 字段模板：{template}
判断用户本条消息是否是对该追问的直接回答：
- 是（给出追问要的信息、确认、或选项答复）→ answers=true，intent 必须填挂起意图（不得按消息本身重新分类），输出合并后的完整 data（保留此前字段，补入本条新信息；模板为空则 data 为 {{}}）
- 否（新话题：查询/报告/记账以外的请求，或与追问无关的任何内容）→ answers=false，data 为 {{}}
常见误判提醒：「先看看花了多少」「帮我查…」「记一笔…」这类完整的新请求不是回答，即使其中出现数字。
严格 JSON：{{"answers":true,"intent":"","data":{{}}}}"""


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
        hitl_data=json.dumps(state.get("hitl_data") or {}, ensure_ascii=False, default=str),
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

    # Statement-flow answers (序号/改A/填C/密码/账户名/全部/忽略) carry no
    # classifiable meaning — a password is opaque, an account name would
    # re-route to query_accounts. Always hand them back to the asking node;
    # the node rejects unparseable answers instead of hijacking new topics.
    if (state.get("pending_question") or "").strip() and state.get("intent") == "parse_statement":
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
        (state.get("text") or "").strip().lower() in _MENU_ANSWERS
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
    if confidence < 0.4:
        return {
            "intent": "help",
            "intent_confidence": confidence,
            "answers_pending": not pending_question,
            "reply": "抱歉我没太理解，能换个说法吗？你是要：\n💸 记账\n🔍 查账\n📊 报告\n💰 预算\n🔄 更新/删除",
        }
    intent = p.get("intent", "help")
    data = p.get("data") or {}

    # Attachment overrides BEFORE extraction — a forced receipt/statement
    # intent must not pay for a wasted extractor call. The LLM keeps picking
    # record-flavored intents for photo-accompanied texts without this.
    if state.get("image_path") and intent in (
        "record_transaction", "query_accounts", "query_transactions",
        "switch_ledger", "adjust_balance", "update_account",
        "update_or_delete_transaction", "create_account",
    ):
        intent = "parse_receipt"
        data = {}
    if state.get("file_path") and intent != "parse_statement":
        intent = "parse_statement"
        data = {}

    # Fat-intent slots come from the per-intent extractor. The skip when the
    # router already produced usable data is the unit-test seam: canned router
    # payloads inject slots directly, so no second LLM call fires. The router
    # sometimes leaks slots against its instructions — all-null leaks count as
    # empty; anything usable is kept but deterministic date rules sanitize it
    # (rule wins, never merged).
    if intent in EXTRACTED_INTENTS:
        if data and any(v not in (None, "", {}, []) for v in data.values()):
            sanitize_date_fields(intent, state.get("text") or "", data)
        else:
            data = await extract_slots(intent, state)
    elif intent in ("budget_set", "budget_status") and data:
        sanitize_budget_period(state.get("text") or "", data)

    return {
        "intent": intent,
        "intent_confidence": confidence,
        "detected_currency": p.get("detected_currency"),
        "currency_mismatch": p.get("currency_mismatch", False),
        "preliminary_data": data,
        # False only for an unrelated message during a pending window — the
        # flag tells merge points to drop stale hitl_data; True otherwise
        "answers_pending": not pending_question,
    }
