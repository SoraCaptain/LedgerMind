"""Intent classification node — LLM prompt + node implementation."""

import json
from datetime import datetime

from app.agent.graphs.resolvers import _build_entity_context
from app.agent.graphs.utils import _safe_json
from app.agent.local_models import get_text_llm
from app.agent.state import LedgerGraphState

# Short answers that mean "option N / yes / no" for a pending menu question —
# never free-form content the classifier should interpret on its own
_MENU_ANSWERS = {
    "1", "2", "3", "4", "①", "②", "③", "④",
    "yes", "y", "no", "n", "是", "否", "好", "确认", "取消", "算了", "ok",
}

INTENT_PROMPT = """你是 LedgerMind 记账助手的意图识别模块。
根据用户输入和上下文，输出 JSON 识别意图。

当前上下文：今天是 {today}（今天为星期{weekday_cn}），账本 {ledger_name} ({ledger_currency})，对话历史 {history}

已知实体（实时查询，供模糊匹配参考）：
{known_entities}

用户习惯：{habit_context}
（记账时若用户未提账户/分类，可从上述习惯默认填充 account/category；金额与货币必须来自用户输入，绝不默认）
用户画像：{profile_context}
{resume_context}
支持的意图及 data 字段：
1. record_transaction → {{"type":"expense|income|transfer","amount":数字,"currency":"货币码","category":"分类","account":"账户","to_account":"转入账户","title":"摘要","merchant":"商家","notes":"备注","date":null}}
   若用户货币(detected_currency)≠账本货币→设currency_mismatch=true，保持用户货币不变。
   date 是交易【实际发生日期】YYYY-MM-DD：用户提到过去的日期（如"昨天""前天""上周二""8月3号"）时，根据上面的今天日期换算成绝对日期填入；今天或未提及则填null。

2. query_transactions → {{"limit":10,"type":"expense|income|null","category":"","account":"","target_ledger":""}}  (category=分类名过滤，用户想看某分类的消费明细/包括哪些时填，如「饮食包括哪些」→饮食；account=账户名过滤，用户点名某账户的明细/支出时填，如「日本旅游账户的支出」→日本旅游；未提则留空。target_ledger：用户点名另一本账本查交易时填账本名；追问上一轮报告的分类明细时必须继承该报告的 target_ledger，如上一轮是「日币账本」的报告、本轮问「其它包括哪些」→target_ledger=日币；未点名且上文无报告账本则留空=当前账本)
3. report_summary → {{"period":"today|week|month|year","display_currency":"","target_ledger":""}}  (用户要【当前时段】汇总时触发：今天/本周/本月/今年花了多少、收支如何。display_currency：用户明确要按另一种货币统计时填3位货币码，如「用日元统计这个月」→JPY（日元→JPY、港币→HKD、美元→USD、人民币→CNY、欧元→EUR、英镑→GBP）；未提货币则留空=按账本货币。target_ledger：用户点名要在另一本账本上统计时填账本名，如「本月账本 日币花了多少」→日币；未点名留空=当前账本。区分：「用X币统计/折算/换成X币」→display_currency；「X账本」「账本X」（X为账本名或货币别名）→target_ledger）
4. create_account → {{"name":"","type":"bank|alipay|wechat|cash|credit_card|debit_card|savings_card|investment|other","currency":"","number":""}}  (number=卡号/账号，用户提到卡号或账号数字时填，如「新建账户 汇丰银行 HKD 123-456789-001」)
   currency 仅在用户明确说明账户货币时填写；未说明必须留空（系统会反问）。
5. manage_categories → {{"action":"create|list","name":"","type":"expense|income|transfer"}}
6. add_currency → {{"code":"","name":""}}
7. exchange_rate_query → {{"from_currency":"","to_currency":""}}
8. switch_ledger → {{"target_name":"","target_currency":""}}
9. help → {{}}
10. report_period → {{"period":"202607","type":"monthly|annual|custom","start_date":null,"end_date":null,"display_currency":"","target_ledger":""}}  (用户要【特定或过去时段】的报告时触发。type=monthly：单月报告，如「上个月的报告」「9月账单」「202608汇总」，根据上方今天的日期把相对月份换算成YYYYMM填入period；type=annual：整年报告，如「2025年的报告」「去年汇总」，period=YYYY；type=custom：跨月或任意起止时段，如「九月底到十月初」「上周」「8月20日到9月5日的开销」，必须填start_date和end_date（YYYY-MM-DD，按今天日期换算相对表述；模糊词取合理近似：月底≈当月20日、月初≈当月10日），报告会显示所用区间。display_currency/target_ledger同report_summary：display_currency=「用X币统计/折算」的展示货币3位码；target_ledger=用户点名的另一本账本名（如「九月底到十月初 账本 日币 的开销」→target_ledger=日币），两者可同时填（如「用港币统计 日币账本 九月的开销」→display_currency=HKD、target_ledger=日币）。「本月/这周/今天/今年」这类当前时段则用report_summary)
11. budget_set → {{"period":"202607","total_limit":10000,"per_category_limits":{{"饮食":5000,"交通":1000}}}}
12. budget_advice → {{"total_limit":10000}}   (recommend split based on habit)
13. budget_status → {{"period":"202607"}}      (check budget vs actual)
14. update_or_delete_transaction → {{"action":"update|delete","tx_id":1,"updates":{{"title":"...","amount":50}}}}
15. parse_receipt → {{}}  (当用户发送了图片或提到图片时触发。data为空，实际字段从OCR/VLM提取)
16. create_ledger → {{"name":"账本名称","currency":"3位货币码"}}  (用户想创建/新建/添加账本时触发。从自然语言提取账本名字和3位货币码；自然语言映射：日元→JPY、港币→HKD、美元→USD、人民币→CNY、欧元→EUR、英镑→GBP)
17. adjust_balance → {{"account":"账户名","mode":"set|add","amount":数字,"reason":"原因(可选,用户没提就不要编)"}}  (用户想修改/调整账户余额时触发。mode=set：amount是目标余额，如「汇丰银行修改余额为1000」「余额改成5000」「设置余额8000」；mode=add：amount是相对增减量(可负,如-50或+100)，如「余额加500」「调低100」「余额减少50」。用户说“修改/改成/设为某个数值”而没有加/减/调高/调低等增减字眼时，mode必须填set)
18. update_account → {{"name":"","updates":{{"currency":"","name":"","type":"","number":"","off_book":true或false}}}}  (用户想修改/更新已有账户的属性（默认货币/改名/账户类型/卡号/表外状态）。number=卡号/账号，如「把汇丰银行的卡号设为123-456789-001」；「清除卡号」填空串时触发。updates 只包含用户明确要改的字段。off_book=true 的说法包括：表外、非个人账户、非本人账户、公司的钱/公账、代付账户、报销账户、不是我的钱——如「把公司卡设为表外」「这张卡是非个人账户」「这是公司的钱」；说成个人账户/我自己的账户/转回普通 则填false)
19. update_ledger → {{"target_name":"原账本名","new_name":"新账本名"}}  (用户想给账本改名/重命名时触发。账本货币不可修改，只改名字)
20. delete_ledger → {{"target_name":"要删除的账本名","target_currency":""}}  (用户想删除/移除整个账本时触发，注意与删除单笔交易(update_or_delete_transaction)区分。删除账本是高危操作，系统会另行确认)
21. query_ledger_currency → {{"target_name":"账本名","target_currency":""}}  (用户想查询某账本用的货币/币种时触发，如「日常账本用什么货币」。不指定账本时 target_name 留空表示查当前账本)
22. query_accounts → {{"action":"list|types|balance","account":"","type":"","name_contains":"","min_balance":null,"max_balance":null}}  (用户想查询/浏览自己的账户或账户元信息时触发。action=types：问可以添加哪些类型的账户；action=list：列出自己的账户，可用条件过滤：type（信用卡→credit_card、借记卡→debit_card、储蓄卡→savings_card、支付宝→alipay、微信→wechat、现金→cash、银行→bank、投资→investment、其他→other）、name_contains（名称模糊匹配）、min_balance/max_balance（余额范围，基准货币）；action=balance：查某个账户的余额，如「支付宝余额多少」「招商银行还剩多少钱」，account填账户名（支持模糊），用户没提具体账户时留空。用户没提的条件必须留空/null)

23. delete_account → {{"name":"账户名"}}  (用户想删除/移除某个支付账户时触发，如「删除支付宝账户」。注意与删除账本(delete_ledger)、删除单笔交易(update_or_delete_transaction)区分。删除账户是高危操作，系统会另行确认，name填用户提到的账户名（可模糊）)
24. analysis → {{}}  (自由分析/对比/趋势/预测/挖掘/计算类问题——需要组合多个数据或经过计算才能回答，如「这个月和上个月哪个分类花得多」「按现在的速度月底会花多少」「我有哪些订阅」「帮我算一下AA每人多少」。注意边界：单纯问「本月/今天花了多少」是report_summary，「上个月的报告」是report_period，只有需要对比、预测、找规律、或纯计算时才用analysis)
25. parse_statement → {{}}  (用户发送银行/信用卡月结单 PDF 文件，或明确要求对账/核对账单/核对月结单。data 为空，交易明细从 PDF 提取。注意：「9月账单」这类要看某月消费报告的是 report_period，不是本意图)

省略式追问：用户消息本身信息不全（如「那上周呢」「再来10笔」「第3笔改成餐饮」「换成日元看看」「饮食呢」）且对话历史里有上一条 assistant 回答时，按对该回答的追问理解：
- 同维度换时段/换范围/换币种/换账本 → 沿用上一轮 intent，继承其 data 中用户本轮未提及的字段（period/type/limit/start_date/end_date/display_currency/target_ledger 等）
- 「第N笔」「那一笔」指上一条交易列表回复中的第 N 条 → 从该回复的 #编号 解析出交易 id 填入 tx_id（update_or_delete_transaction）
- 追问上一回答的细分：为什么/对比/趋势/多分类汇总 → intent=analysis；只看某分类/账户的明细列表 → query_transactions（category/account 过滤，并继承上一轮报告的 target_ledger）；追问上轮统计/报告的口径或范围（如「统计是否包括X账户的支出」「X算进去了吗」「怎么没算X」）→ intent=analysis（由分析节点查证后回答，不要改成明细列举）
对话历史为空或消息本身信息完整时，忽略本条，按消息本身独立分类；若上下文提示存在待回答的追问（resume 场景），本条不适用，以该提示的规则为准。

若无法明确判断意图，confidence应 < 0.5，intent填help。

严格 JSON：{{"intent":"<意图>","confidence":0.0~1.0,"answers_pending":true,"data":{{...}},"detected_currency":"CNY|null","currency_mismatch":false}}"""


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

    llm = get_text_llm(temperature=0.0)
    history = json.dumps(state.get("conversation_history", [])[-6:], ensure_ascii=False)
    known_entities = ""
    try:
        known_entities = _build_entity_context(
            state.get("user_id"),
            state.get("current_ledger_id"),
            state.get("current_ledger_name"),
        )
    except Exception:
        known_entities = ""
    pending_question = (state.get("pending_question") or "").strip()
    hitl_data = state.get("hitl_data") or {}
    image_note = ""
    # text + statement PDF: the note is supplementary (account hint) — the
    # file itself always means reconcile (deterministic override below)
    if state.get("file_path"):
        image_note = "注意：用户本条消息附带了一份月结单 PDF 文件，附言仅作账户提示。intent 必须是 parse_statement。\n"
    elif state.get("image_path"):
        # text + image: recording-flavored text means "record THIS receipt" —
        # parse_receipt (amount from OCR), not record_transaction
        image_note = "注意：用户本条消息附带了一张图片。只要文本是记账/记录/金额/消费类含义（如「记账」「午餐」「日元旅游」），intent 必须是 parse_receipt——金额等字段从图片提取，不向用户追问金额。除非文本明确表达了其他意图（如查询、改账本），才选其他 intent。\n"
    if pending_question:
        resume_context = (
            image_note
            + f"当前系统正在等待用户回答上一条追问：「{pending_question}」\n"
            f"此前已提取的字段（仅当本条消息是对该追问的回答时才可合并）：{json.dumps(hitl_data, ensure_ascii=False, default=str)}\n"
            "请先判断用户本条消息是否是对该追问的回答：\n"
            "- 是（直接给出追问要的信息）→ answers_pending=true，结合对话历史与此前字段，输出合并后的完整 intent 和 data（保留用户此前已提供的信息，补齐新信息）\n"
            "- 否（新话题、与追问无关）→ answers_pending=false，忽略此前字段，仅按本条消息本身独立分类"
        )
    else:
        resume_context = image_note
    prompt = INTENT_PROMPT.format(
        today=datetime.utcnow().strftime("%Y-%m-%d"),
        weekday_cn="一二三四五六日"[datetime.utcnow().weekday()],
        ledger_name=state.get("current_ledger_name", ""),
        ledger_currency=state.get("current_ledger_currency", "HKD"),
        history=history,
        known_entities=known_entities,
        habit_context=state.get("habit_context") or "无",
        profile_context=state.get("profile_context") or "无",
        resume_context=resume_context,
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
            "reply": "抱歉我没太理解，能换个说法吗？你是要：\n💸 记账\n🔍 查账\n📊 报告\n💰 预算\n🔄 更新/删除",
        }
    intent = p.get("intent", "help")
    # An attached image makes the text SUPPLEMENTARY to the receipt. Recording
    # text means "record THIS receipt"; a bare account name gets classified as
    # an account QUERY (or, worse, 「日元」 as switch_ledger — ledger 日币!) —
    # with a photo attached they all mean "book it here". Deterministic
    # override: the LLM keeps picking these without the image.
    if state.get("image_path") and intent in (
        "record_transaction", "query_accounts", "query_transactions",
        "switch_ledger", "adjust_balance", "update_account",
        "update_or_delete_transaction", "create_account",
    ):
        intent = "parse_receipt"
    if state.get("file_path") and intent != "parse_statement":
        intent = "parse_statement"

    return {
        "intent": intent,
        "intent_confidence": confidence,
        "detected_currency": p.get("detected_currency"),
        "currency_mismatch": p.get("currency_mismatch", False),
        "preliminary_data": p.get("data", {}),
        # missing field ⇒ assume it answers (back-compat with payloads that
        # predate the field — e.g. canned test LLMs)
        "answers_pending": p.get("answers_pending", True),
    }
