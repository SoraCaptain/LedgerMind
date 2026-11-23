"""Per-intent slot extraction — focused prompts, one per field-heavy intent.

The router (classifier.py) only picks an intent; the slot rules for the five
fat intents live here. Deterministic date rules run AFTER the LLM: when a
rule matches the user text, the rule wins (LLM output for that field is
replaced, never merged).
"""

import json
import re
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from app.agent.graphs.resolvers import _build_entity_context
from app.agent.graphs.utils import _safe_json
from app.agent.local_models import get_text_llm

# Intents whose slots are extracted here; the router prompt returns data={}
# for these and classifier_node calls extract_slots().
EXTRACTED_INTENTS = frozenset({
    "record_transaction", "query_transactions", "report_summary",
    "report_period", "update_or_delete_transaction", "scheduled_txn",
})

_CN_WD = "一二三四五六日"  # Monday..Sunday; 天 alias mapped to 6 in _wd_idx


def _wd_idx(ch: str) -> int:
    return _CN_WD.index(ch) if ch != "天" else 6


def _safe_date(y: int, m: int, d: int) -> date | None:
    """None on user-typo dates (4月31日/2月29日非闰年) — no rule match, the
    LLM's answer or the node's clarify flow takes over instead of a 500."""
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _shift_year(d: date, dy: int) -> date | None:
    try:
        return d.replace(year=d.year + dy)
    except ValueError:  # Feb 29 in a non-leap target year
        return None


def _resolve_single_date(text: str, today: date) -> date | None:
    """Deterministic single-date resolution; None = no rule matched."""
    if "今天" in text or "今日" in text:
        return today
    if "大前天" in text:
        return today - timedelta(days=3)
    if "前天" in text:
        return today - timedelta(days=2)
    if "昨天" in text:
        return today - timedelta(days=1)
    m = re.search(r"(\d+)\s*天前", text)
    if m:
        return today - timedelta(days=int(m.group(1)))
    for prefix, weeks in (("上上周", 2), ("上周", 1)):
        m = re.search(prefix + r"([一二三四五六日天])", text)
        if m:
            last_mon = today - timedelta(days=today.weekday() + 7 * weeks)
            return last_mon + timedelta(days=_wd_idx(m.group(1)))
    m = re.search(r"本月(\d{1,2})[日号]", text)
    if m:
        return _safe_date(today.year, today.month, int(m.group(1)))
    # 号/日 optional — 「8月15那笔」is a day too; a money unit (incl. slang 刀) or
    # another digit right after the day (8月15刀 / 8月1500) is an amount, never a date
    m = re.search(
        r"(?:(大前|[前去今明后])年|(\d{4})\s*年)?\s*(\d{1,2})月(\d{1,2})(?:[日号])?(?![\d元件块毛蚊折倍刀])",
        text,
    )
    if m:
        rel, explicit_y, mo, day = m.groups()
        if explicit_y is not None:
            y = int(explicit_y)
        elif rel is not None:
            y = today.year + _YEAR_OFFSETS[rel]
        else:
            y = today.year
        d = _safe_date(y, int(mo), int(day))
        if d is None:
            return None
        # a stated year (去年/前年/大前年/后年/今年/20XX年) pins it; only a
        # bare future date is assumed to be last year's occurrence
        if rel is None and explicit_y is None:
            return _shift_year(d, -1) if d > today else d
        return d
    return None


# Dotted/slash calendar dates (10.10、10/10、2026.10.10), optionally pinned by
# an explicit or relative year word. A token wearing a money/discount suffix
# or a currency prefix is a decimal amount, not a date.
_DOT_DATE_RE = re.compile(
    r"(?<![\d.¥$￥€£])(?:(20\d{2})\s*(?:年\s*|[./])|(大前|[前去今明后])年\s*)?"
    r"(\d{1,2})\s*[./]\s*(\d{1,2})(?!\d)(?![元件块毛蚊折倍刀])")
_YEAR_OFFSETS = {"大前": -3, "前": -2, "去": -1, "今": 0, "明": 1, "后": 2}


def _resolve_dotted_date(text: str, today: date, amount=None) -> date | None:
    """Dotted/slash date (10.10、2026/10/10、去年9.20); month-first, same year
    logic as the 月日 rule — an explicit or relative year word pins, a bare
    future date assumes last year's occurrence. A token the extractor already
    consumed as the amount is money — skipped, later dotted tokens in the text
    still get their chance."""
    try:
        amt = Decimal(str(amount)) if amount is not None else None
    except (InvalidOperation, ValueError):
        amt = None
    for m in _DOT_DATE_RE.finditer(text):
        y_explicit, rel = m.group(1), m.group(2)
        mo, day = int(m.group(3)), int(m.group(4))
        if amt is not None and amt == Decimal(f"{mo}.{day}"):
            continue
        if y_explicit is not None:
            d = _safe_date(int(y_explicit), mo, day)
        elif rel is not None:
            d = _safe_date(today.year + _YEAR_OFFSETS[rel], mo, day)
        else:
            d = _safe_date(today.year, mo, day)
            if d is not None and d > today:
                d = _shift_year(d, -1)
        if d is not None:
            return d
    return None


_RANGE_RE = re.compile(
    r"(?:(20\d{2})\s*年)?(\d{1,2})月(\d{1,2})[日号]?\s*(?:到|至|—|-|~)\s*(?:(20\d{2})\s*年)?(\d{1,2})月(\d{1,2})[日号]?")
# 「8月20日到今天/至今」— relative end the clarify message itself suggests
_RANGE_TO_NOW_RE = re.compile(
    r"(?:从|自)?\s*(?:(20\d{2})\s*年)?(\d{1,2})月(\d{1,2})[日号]?\s*(?:到|至|—|-|~)?\s*(?:今天|至今)")
_MONTH_RE = re.compile(r"(\d{1,2})月(?!\d{1,2}[日号])")
_YEAR_RE = re.compile(r"(20\d{2})\s*年")

# Vague time words with no concrete range — report nodes clarify (HITL)
# instead of guessing; (?<!项) keeps 项目前期 out.
_VAGUE_TIME_RE = re.compile(r"(?<!项)(?:目前|最近)")
_CONCRETE_TIME_RE = re.compile(
    r"今天|今日|昨|前天|本周|这周|上周|上上周|下周|本月|这个月|这月|上月|上个月|下月|下个月|今年|去年|明年|"
    r"\d+\s*(?:天|周|个?月|年|[日号])|"
    r"[一二两三四五六七八九十半]+\s*(?:个月|周|天|年)")


def period_is_vague(text: str) -> bool:
    """Bare 目前/最近 with no concrete range anywhere — report nodes must
    ask back rather than silently pick a window."""
    return bool(_VAGUE_TIME_RE.search(text)) and not _CONCRETE_TIME_RE.search(text)


_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_num(s: str) -> int | None:
    if s.isdigit():
        return int(s)
    if "十" not in s:
        return _CN_DIGITS.get(s)
    tens, _, ones = s.partition("十")
    if (tens and tens not in _CN_DIGITS) or (ones and ones not in _CN_DIGITS):
        return None
    return (_CN_DIGITS.get(tens, 1) if tens else 1) * 10 + (_CN_DIGITS.get(ones, 0) if ones else 0)


# 个月 requires the 个 so a bare 「12月」 stays a calendar month;
# (?!前) keeps 「3天前」 a point-in-time, not a window.
_DUR_RE = re.compile(r"(?:最?近)?的?\s*([一二两三四五六七八九十\d]+|半)\s*(个月|天|周|年)(?!前)")


def _months_back_start(today: date, n: int) -> date:
    """1st day of the month n-1 months before today's (n=1 → 本月1号)."""
    d = today.replace(day=1)
    for _ in range(n - 1):
        d = (d - timedelta(days=1)).replace(day=1)
    return d


def _resolve_duration_window(text: str, today: date) -> dict:
    """「近/最近N个月|N天|N周|N年|半年|半个月」→ custom window ending today."""
    m = _DUR_RE.search(text)
    if not m:
        return {}
    raw, unit = m.group(1), m.group(2)
    if raw == "半":
        start = _months_back_start(today, 6) if unit == "年" else today - timedelta(days=14)
        return {"type": "custom", "start_date": start.isoformat(), "end_date": today.isoformat()}
    n = _cn_num(raw)
    if n is None or n < 1:
        return {}
    if "月" in unit:
        start = _months_back_start(today, n)
    elif "年" in unit:
        if n > 10:  # a 4-digit year like 2025年 belongs to _YEAR_RE, not a window
            return {}
        start = _months_back_start(today, n * 12)
    elif "天" in unit:
        start = today - timedelta(days=n - 1)
    else:
        start = today - timedelta(days=7 * n - 1)
    return {"type": "custom", "start_date": start.isoformat(), "end_date": today.isoformat()}


def _resolve_period_fields(text: str, today: date) -> dict:
    """Deterministic overrides for report_period fields; {} = no rule matched."""
    # explicit year+month wins: 「2025年9月」 must not become most-recent-past;
    # a following 日/号 means it's a range endpoint — leave it to _RANGE_RE
    m = re.search(r"(20\d{2})\s*年\s*(\d{1,2})月(?!\d{1,2}[日号])", text)
    if m and 1 <= int(m.group(2)) <= 12:
        return {"type": "monthly", "period": f"{int(m.group(1))}{int(m.group(2)):02d}"}
    r = _resolve_duration_window(text, today)
    if r:
        return r
    m = _RANGE_TO_NOW_RE.search(text)
    if m:
        y = int(m.group(1)) if m.group(1) else today.year
        start = _safe_date(y, int(m.group(2)), int(m.group(3)))
        if start and start > today:  # 「12月20日到今天」 said in January
            start = _shift_year(start, -1)
        if start and start <= today:
            return {"type": "custom", "start_date": start.isoformat(), "end_date": today.isoformat()}
        return {}
    m = _RANGE_RE.search(text)
    if m:
        y = today.year
        y1 = int(m.group(1)) if m.group(1) else y
        y2 = int(m.group(4)) if m.group(4) else y1  # bare end inherits start's year
        start = _safe_date(y1, int(m.group(2)), int(m.group(3)))
        end = _safe_date(y2, int(m.group(5)), int(m.group(6)))
        if start and end:
            if start > today:  # spoken late in the year about last year's window
                start, end = _shift_year(start, -1), _shift_year(end, -1)
            if start and end and end < start:  # 「12月20日到1月10日」 — end is next year
                end = _shift_year(end, 1)
            if start and end and end >= start:
                return {"type": "custom", "start_date": start.isoformat(), "end_date": end.isoformat()}
        return {}
    m = re.search(r"上上?周", text)  # 上周 / 上上周 → that week Mon..Sun
    if m and not re.search(r"上上?周[一二三四五六日天]", text):
        weeks = 2 if m.group(0) == "上上周" else 1
        mon = today - timedelta(days=today.weekday() + 7 * weeks)
        return {"type": "custom", "start_date": mon.isoformat(),
                "end_date": (mon + timedelta(days=6)).isoformat()}
    if "上个月" in text or "上月" in text:
        last = today.replace(day=1) - timedelta(days=1)
        return {"type": "monthly", "period": last.strftime("%Y%m")}
    if "下个月" in text or "下月" in text:
        nm = (today.replace(day=28) + timedelta(days=5)).replace(day=1)
        return {"type": "monthly", "period": nm.strftime("%Y%m")}
    if "这个月" in text or "本月" in text:
        return {"type": "monthly", "period": today.strftime("%Y%m")}
    m = _MONTH_RE.search(text)
    if m:
        mo = int(m.group(1))
        if 1 <= mo <= 12:
            y = today.year - 1 if "去年" in text or today.month <= mo else today.year
            return {"type": "monthly", "period": f"{y}{mo:02d}"}
    d = _resolve_dotted_date(text, today)  # 「10.10的支出」单日；区间留给 LLM
    if d and len(_DOT_DATE_RE.findall(text)) < 2:
        return {"type": "custom", "start_date": d.isoformat(), "end_date": d.isoformat()}
    if "今年" in text:  # bare 今年 with no month anywhere
        return {"type": "annual", "period": str(today.year)}
    if "去年" in text:  # bare 去年 with no month anywhere
        return {"type": "annual", "period": str(today.year - 1)}
    if "月" not in text:  # explicit year, no month anywhere → annual
        m = _YEAR_RE.search(text)
        if m:
            return {"type": "annual", "period": m.group(1)}
    return {}


def _apply_date_rules(intent: str, text: str, data: dict, today: date) -> None:
    if intent == "record_transaction":
        d = _resolve_single_date(text, today)
        if d is None:
            d = _resolve_dotted_date(text, today, data.get("amount"))
        if d:
            data["date"] = d.isoformat()
    elif intent == "scheduled_txn":
        m = re.search(r"每周([一二三四五六日天])", text)
        if m:
            # strictly after today — an anchor of today records one period out
            delta = (_wd_idx(m.group(1)) - today.weekday()) % 7 or 7
            data["start_date"] = (today + timedelta(days=delta)).isoformat()
        else:
            m = re.search(r"每(?:个)?月(?:的)?(\d{1,2})[号日]", text)
            if m:
                day = int(m.group(1))
                if 1 <= day <= 31:
                    # the anchor must carry day N itself: 「每月31号」 said in a
                    # 30-day month anchors on the next month that HAS a 31st —
                    # clamping to the current month would pin every future
                    # occurrence to the wrong day (every N≤31 exists within 12)
                    y, mth = today.year, today.month
                    for _ in range(13):
                        if monthrange(y, mth)[1] >= day:
                            cand = date(y, mth, day)
                            if cand > today:
                                data["start_date"] = cand.isoformat()
                                break
                        mth += 1
                        if mth > 12:
                            y, mth = y + 1, 1
    elif intent == "report_period":
        data.update(_resolve_period_fields(text, today))
    elif intent == "report_summary":
        # only windows the period enum can express exactly; everything else
        # (近两个月、近30天…) stays with the LLM or delegates to report_period
        m = _DUR_RE.search(text)
        if not m:
            return
        n = _cn_num(m.group(1))
        unit = m.group(2)
        if n == 1 and "月" in unit:
            data["period"] = "month"
        elif n == 1 and "天" in unit:
            data["period"] = "today"
        elif n == 1 and "年" in unit:
            data["period"] = "year"
        elif n == 3 and "月" in unit:
            data["period"] = "3m"


def sanitize_date_fields(intent: str, text: str, data: dict) -> None:
    """Deterministic rules applied to slots from ANY source — a router that
    leaked fat-intent slots, or extractor output. A matching rule always wins."""
    _apply_date_rules(intent, text, data, date.today())


# ISO day inside an original_ref (AA_REPAY_DESIGN §3.5): hyphens are date separators only in this
# full year-led form — a bare「10-10」reads as a range/arithmetic, and 7-11 is a merchant
_REF_ISO_DATE_RE = re.compile(r"(?<![\d.-])(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")


def resolve_ref_date(text: str, today: date, amount=None) -> date | None:
    """Absolute day named in a refund's original_ref (「8月15号100块那笔」):
    ISO first, then the record date rule's single-date forms (月日 / the
    今天·昨天·前天 family) and the dotted/slash forms — same year logic as
    the record rule (a bare future 8月15号 is last year's; an expense has
    already happened). ``amount`` is the refund's own amount: a dotted token
    equal to it is money, not a date. None = no date signal; the candidate
    search then runs undated."""
    m = _REF_ISO_DATE_RE.search(text or "")
    if m:
        return _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return (
        _resolve_single_date(text or "", today)
        or _resolve_dotted_date(text or "", today, amount)
    )


def sanitize_budget_period(text: str, data: dict) -> None:
    """Period-only sanitization for the thin budget intents (YYYYMM fields).
    Annual results (今年/去年 → "2026") must never leak into a YYYYMM slot."""
    r = _resolve_period_fields(text, date.today())
    if r.get("type") == "monthly":
        data["period"] = r["period"]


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
    "manage_categories": '21 {{"action":"create|list|update","name":"要改的分类名","new_name":"新名称，仅明确说改名/改名为/叫X时填","type":"expense|income|transfer"}}',
    "add_currency": '22 {{"code":"3位货币码","name":""}}',
    "exchange_rate_query": '23 {{"from_currency":"","to_currency":""}}',
    "adjust_balance": '24 {{"account":"账户名","mode":"set|add","amount":数字,"reason":"原因，用户没提就不要编"}}（说改成/设为→set；加/调高→amount正数；减/少了/调低→amount负数）',
    "merge_accounts": '25 {{"source":"被合并的账户名（交易全部迁走、账户删除）","target":"保留的账户名"}}',
}



# ── family dispatch (second-level for the coarse front-door labels) ──────

MANAGE_MEMBERS = (
    "create_ledger", "update_ledger", "delete_ledger", "switch_ledger",
    "query_ledger_currency", "create_account", "update_account",
    "delete_account", "query_accounts", "manage_categories",
    "add_currency", "exchange_rate_query", "adjust_balance",
    "merge_accounts",
)
BUDGET_MEMBERS = ("budget_set", "budget_advice", "budget_status")

_MANAGE_DISPATCH_PROMPT = """你是管理操作分发模块。用户消息属于管理类（账户/账本/分类/货币/汇率/余额），选出具体操作并抽取字段。
今天是 {today}。当前账本 {ledger_name} ({ledger_currency})。
对话历史：{history}
操作清单（intent 值 → data 字段模板，仅在用户明确提到时填）：
{members}
区分要点：
- delete_account（删支付账户）≠ delete_ledger（删整本账本）；删单笔交易不属管理类
- switch_ledger=换到/切到【已有】账本；create_ledger=新建账本
- query_accounts 的 action=balance 是【查】余额；adjust_balance 是【改/调】余额（「余额改成X」mode=set；「加/调高」amount 正数；「减/少了/调低」负数）
- query_ledger_currency 问账本用什么货币；add_currency 添加货币支持；exchange_rate_query 查汇率
- merge_accounts=合并账户（把A的都记到B/并入/合并到，删A留B）→ source=被删的，target=保留的；只是改名/改属性用 update_account
- manage_categories 的 action=update 是【改】已有分类：「改成/改为+类型词」（income/expense/transfer/收入/支出/转账）是改 type，绝不把类型词填进 new_name；只有明确说「改名/改名为/换名/改叫X」才填 new_name；看分类列表 action=list；新建 action=create
输入可能是繁体中文或英文：按语义匹配操作（create/delete/switch/rename/merge…对应新建/删除/切换/改名/合并，如 switch to the yen ledger→switch_ledger）；名称类字段照抄用户原文，不翻译不改繁简。
严格输出 JSON：{{"intent":"<操作名>","data":{{...}}}}"""

_BUDGET_DISPATCH_PROMPT = """你是预算操作分发模块。选出具体预算操作并抽取字段。
今天是 {today}。当前账本 {ledger_name} ({ledger_currency})。相对月份按今天换算成 YYYYMM。
对话历史：{history}
操作清单（intent 值 → data 字段模板，仅在用户明确提到时填）：
{members}
区分要点：
- budget_set=设置/定预算（含分类限额）；budget_advice=建议/规划/推荐预算方案；budget_status=执行情况/还剩多少/超了没
输入可能是繁体中文或英文（set a budget→budget_set、advice/plan a budget→budget_advice、how much is left→budget_status；this month→本月 YYYYMM）。
严格输出 JSON：{{"intent":"<操作名>","data":{{...}}}}"""


def _strip_number(line: str) -> str:
    # template values carry a historical list-number prefix ("5 {...}")
    return line.split(" ", 1)[1] if line[:1].isdigit() else line


async def dispatch_family(family: str, state: dict) -> dict:
    """Second-level dispatch for a coarse front-door label: picks the member
    intent and its thin slots in one focused call. Garbage → help."""
    members = MANAGE_MEMBERS if family == "manage" else BUDGET_MEMBERS
    template = _MANAGE_DISPATCH_PROMPT if family == "manage" else _BUDGET_DISPATCH_PROMPT
    lines = "\n".join(
        f"{m} {_strip_number(THIN_SLOT_TEMPLATES[m])}" for m in members)
    today = date.today()
    prompt = template.format(
        today=today.isoformat(),
        ledger_name=state.get("current_ledger_name", ""),
        ledger_currency=state.get("current_ledger_currency", "HKD"),
        history=json.dumps((state.get("conversation_history") or [])[-6:], ensure_ascii=False),
        members=lines,
    )
    resp = await get_text_llm(temperature=0.0).ainvoke([
        {"role": "system", "content": prompt},
        {"role": "user", "content": state.get("text") or ""},
    ])
    p = _safe_json(resp.content)
    if isinstance(p, dict) and p.get("intent") in members:
        return {"intent": p["intent"], "data": p.get("data") or {}}
    return {"intent": "help", "data": {}}


# ── extractor prompts ───────────────────────────────────────────────

_RECORD = """你是记账字段抽取模块。只抽取字段，不判断意图。
今天是 {today}（星期{weekday_cn}）。当前账本 {ledger_name}，账本货币 {ledger_currency}。
已知实体（分类/账户，供名称匹配参考）：
{known_entities}
用户习惯：{habit_context}
（用户未提账户/分类时可从习惯默认填充 account/category；金额与货币必须来自用户输入，绝不默认）
对话历史（供追问指代消解）：{history}
{resume_context}
把用户消息抽取为一笔交易，严格输出 JSON：
{{"type":"expense|income|transfer|refund|proxy_out|proxy_in","amount":数字|null,"currency":"3位货币码|null","category":"","account":"","to_account":"仅转账填","to_amount":数字|null,"original_ref":"仅退款填：原支出引用（#序号/商户/标题/原价/大概日期）","proxy_ref":"仅代购回款填：垫付交易引用（#序号/买的东西/商户/大概日期）","title":"一句话摘要","merchant":"","notes":"","date":"YYYY-MM-DD|null"}}
规则：
- type：退款/退货/退回/退了/冲正 → refund（绝不当 income）；amount = 实际退回到账金额（扣了手续费就是到手数）；account = 退款到账账户，未提则留空（默认退回原支付账户）；category 不填（自动沿用原支出）；AA/拼单的还款同 refund（触发词：AA还(我|了)/AA收/把AA的(钱|款)?(还|转|给)我/(他|她|他们)把(那)?份(钱)?(还|转|给)我，如「小明AA还了我100」「他把他那份100还我了」，绝不当 income，original_ref 照抄原支出线索；句中出现 AA/拼单/份 字样才算 AA 还款，没有这些字样的「他把钱转我了」走代购 proxy_in）；AA 措辞永远走 refund，垫付措辞（代购/垫付/代付）永远走代购，边界在措辞不在金额
- type 代购：帮人垫钱买东西 → proxy_out（触发词：代购/垫付/垫了/代付/帮(朋友|他|她|同事)付/帮买，如「帮朋友垫付了100奶茶钱」）；对方把垫的钱还回来 → proxy_in（触发词：代购收/回款/把(钱|款)(转|给|还)我/垫付(的钱)?还我/报销给我，如「他把代购的钱105转我了」，绝不当 income）；「剩下的他不会给了/认赔/算我的」不是记新账，type 留空
- proxy_ref：代购回款时用户提到的原垫付线索照抄（#12、奶茶那笔、上周帮他买球鞋的100）；用户没提且对话历史有明确所指可从历史填；都没有留空
- original_ref：退款时用户提到的原支出线索照抄（#12、亚马逊那笔、3月5号 100 块那单）；用户没提且对话历史有明确所指（如刚查过那笔）可从历史填；都没有留空
- currency 仅在用户明确提到货币时填：块/元→CNY，港币/港纸→HKD，日元→JPY，美元→USD，欧元→EUR，英镑→GBP。绝不能从对话历史、账本货币或追问选项里推断——哪怕历史出现过货币，仅当前这条用户消息里出现才算
- to_amount：跨币种转账且用户明示到账金额时填到账侧数字（如「恒生转招行 58564.45HKD->50000RMB」→ amount=58564.45、currency=HKD、to_amount=50000）；同币种转账或未明示留 null
- date 是交易【实际发生日期】：相对表述（昨天/前天/上周二/8月3号）换算成绝对日期；点分/斜杠写法（10.10、10/10、2026.10.10）按月.日解析成绝对日期；但带货币单位（10.5元/块）或本身就是小数金额语义（打车10.5）的是金额不是日期；今天或未提及填 null
- 若为对追问的回答（见 resume 说明）：合并此前字段与本条新信息，输出完整结果
输入可能是繁体中文或英文：日期按语义换算（last Tuesday/2 days ago→绝对日期；「上週二」同上周二）；名称类字段（category/account/title/merchant）照抄用户原文的语言与字形，不翻译不改繁简"""

_QUERY_TX = """你是交易查询参数抽取模块。今天是 {today}。
对话历史：{history}
{resume_context}
严格输出 JSON：{{"limit":10,"type":"expense|income|null","category":"","account":"","target_ledger":"","order":""}}
规则：
- category：用户想看某分类的消费明细/某分类包括哪些时填分类名
- account：用户点名某账户的明细/支出时填账户名，如「日本旅游账户的支出」→日本旅游；未提留空
- target_ledger：用户点名另一本账本时填账本名；追问上一轮报告的分类明细时必须继承该报告的账本名；未点名且上文无报告账本则留空
- limit 默认 10；「最近N笔/前N笔/再来N笔/再看N笔/最X的N笔」→ limit=N（「哪笔/那一笔」→ 1）
- order：按金额排序时填——「最高/最大/最多/最贵」→ amount_desc，「最低/最少/最小/最便宜」→ amount_asc；未提及留空
- type：「消费/支出/花销」→ expense，「收入/进账」→ income；未提及填 null
- 若为对追问的回答：合并此前字段与本条新信息
输入可能是繁体中文或英文：top 3/biggest/largest→order=amount_desc、cheapest/smallest→amount_asc、last N→limit=N、the 3rd one=第3笔指代；名称照抄原文不翻译"""

_REPORT_SUMMARY = """你是当前时段汇总参数抽取模块。今天是 {today}。
对话历史：{history}
{resume_context}
严格输出 JSON：{{"period":"today|week|month|year|3m","display_currency":"","target_ledger":""}}
规则：
- period：今天→today，本周→week，本月/这个月→month，今年→year，近三个月/最近三个月→3m
- display_currency：「用X币统计/折算/换成X币看」的展示货币3位码（日元JPY 港币HKD 美元USD 人民币CNY 欧元EUR 英镑GBP）
- target_ledger：「X账本/账本X」（X为账本名或货币别名）→ 填账本名。注意「用X币统计」是展示货币不是账本
- 追问（如「换成日元看看」「那日币账本呢」）：period 继承上一轮，只更新用户本轮提及的字段
输入可能是繁体中文或英文：this month→month、this year→year、in yen/JPY→display_currency=JPY（「換成日元」同）；账本名照抄原文"""

_REPORT_PERIOD = """你是特定时段报表参数抽取模块。今天是 {today}（星期{weekday_cn}）。
对话历史：{history}
{resume_context}
严格输出 JSON：{{"period":"YYYYMM或YYYY","type":"monthly|annual|custom","start_date":null,"end_date":null,"display_currency":"","target_ledger":""}}
规则：
- monthly 单月：period=YYYYMM（「上个月」→上一个月；「9月账单」→最近过去的9月）
- annual 整年：period=YYYY（「2025年的报告」「去年」）
- custom 起止区间：必须填 start_date/end_date（YYYY-MM-DD）。「上周」→上周一到周日；「8月20日到9月5日」按今天换算年份；「10.10或10/10的支出」这类点分单日 → custom start=end=该日；「近/最近N个月/N天/N周/半年」→custom 按今天倒推（如近三个月→两个月前的1号）；模糊词取合理近似（月底≈当月20日，月初≈当月10日）
- display_currency / target_ledger 规则同汇总报表：「用X币统计」→display_currency；「X账本」→target_ledger；两者可同时填
- 若为对追问的回答：合并此前字段与本条新信息
输入可能是繁体中文或英文：last month→上一个月、this August/August statement→最近过去的8月、in USD→display_currency=USD（「上個月」同上月）；账本名照抄原文"""

_UPDATE_DELETE = """你是交易修改/删除参数抽取模块。今天是 {today}。
对话历史：{history}
{resume_context}
严格输出 JSON：{{"action":"update|delete","tx_id":null,"updates":{{"field":"value"}}}}
规则：
- 「第N笔」「那一笔」指上一条交易列表回复中的第 N 条：从该回复的 #编号 解析出交易 id 填 tx_id
- 「#12」「交易12」→ tx_id=12
- updates 只含用户明确要改的字段（title/amount/category/date/account 等），未提及的不填
- 代购垫付认赔：「剩下的X他不会给了/这笔认赔(关了)/差的部分算我的/当坏账」且指代某笔代购垫付 → updates 填 {{"proxy_closed": true}}；「重开/不认赔/又还了钱」→ {{"proxy_closed": false}}（只能在代购垫付上设，tx_id 指向它）
输入可能是繁体中文或英文：the 3rd one/transaction #12 同样解析为 tx_id（「第3筆」同第3笔）；updates 值照抄用户原文"""

_SCHEDULED = """你是定时记账参数抽取模块。今天是 {today}。当前账本 {ledger_name} ({ledger_currency})。
已知实体（分类/账户，供名称匹配参考）：
{known_entities}
对话历史：{history}
{resume_context}
严格输出 JSON：{{"action":"create|list|update|delete","schedule_id":null,"type":"expense|income|transfer|null","amount":null,"currency":"3位货币码|null","frequency":"daily|weekly|monthly|quarterly|yearly|null","account":"","to_account":"仅转账填：转入账户名","to_amount":null,"ledger":"","category":"","title":"","start_date":"YYYY-MM-DD|null","updates":{{}}}}
规则：
- action：新建/设一个…自动记/定时记/每隔…记/定时转/每月自动转X到Y → create；看看/罗列/列出/有哪些/查 → list；改/改成/调成 → update（updates 只含要改的字段）；删/取消/停掉/不要了 → delete
- schedule_id：「#5」「定时5」「规则5」→ 5；上一条定时列表回复中的 #编号 同样解析；未指代则 null
- frequency：每天/每日 → daily；每周 → weekly；每月（未提周期的默认）→ monthly；每季度/每季 → quarterly；每年/年度 → yearly
- start_date：用户指定的记账日：「每月15号」→ 最近将来的15号绝对日期；「每周三」→ 最近将来的周三；只说周期没说日子 → null（默认锚今天）
- type：工资/收入/进账类自动记 → income；转账/定期转/自动转出到另一账户 → transfer；未提默认 expense
- to_account：转账时用户说的转入/目的地账户名照抄（「每月自动转5000到支付宝」→ account=转出侧、to_account=支付宝）；to_amount：跨币种转账用户明说的到账金额；都不是转账就留空
- ledger 仅在用户本条消息明确点名账本时填（如「记到X账本」）；绝不从当前账本或对话历史推断
- currency 仅在用户明确提到货币时填（块/元→CNY 港币→HKD 日元→JPY 美元→USD 欧元→EUR 英镑→GBP），绝不从历史推断
- update 的 updates 支持字段：amount/currency/frequency/account/to_account/to_amount/ledger/category/title/start_date/type，只填用户点名的
- 若为对追问的回答（见 resume 说明）：合并此前字段与本条新信息，输出完整结果
输入可能是繁体中文或英文：every month→monthly、weekly→weekly、set up a recurring rent payment→create；名称类字段照抄用户原文，不翻译不改繁简"""

_PROMPTS = {
    "record_transaction": _RECORD,
    "query_transactions": _QUERY_TX,
    "report_summary": _REPORT_SUMMARY,
    "report_period": _REPORT_PERIOD,
    "update_or_delete_transaction": _UPDATE_DELETE,
    "scheduled_txn": _SCHEDULED,
}


def _resume_block(state: dict) -> str:
    q = (state.get("pending_question") or "").strip()
    hitl = state.get("hitl_data") or {}
    if q:
        return (f"系统正在等待用户回答上一条追问：「{q}」\n"
                f"此前已提取的字段：{json.dumps(hitl, ensure_ascii=False, default=str)}\n"
                "若用户本条消息是对该追问的回答，合并输出完整字段。\n")
    return ""


async def extract_slots(intent: str, state: dict) -> dict:
    """Extract preliminary_data for a fat intent. Returns {} on any parse miss."""
    today = date.today()
    template = _PROMPTS[intent]
    if intent in ("record_transaction", "scheduled_txn"):
        try:
            known = _build_entity_context(state.get("user_id"),
                                          state.get("current_ledger_id"),
                                          state.get("current_ledger_name"))
        except Exception:
            known = ""
        habit = state.get("habit_context") or "无"
    else:
        known, habit = "", "无"
    prompt = template.format(
        today=today.isoformat(),
        weekday_cn="一二三四五六日"[today.weekday()],
        ledger_name=state.get("current_ledger_name", ""),
        ledger_currency=state.get("current_ledger_currency", "HKD"),
        known_entities=known,
        habit_context=habit,
        history=json.dumps((state.get("conversation_history") or [])[-6:], ensure_ascii=False),
        resume_context=_resume_block(state),
    )
    resp = await get_text_llm(temperature=0.0).ainvoke([
        {"role": "system", "content": prompt},
        {"role": "user", "content": state.get("text") or ""},
    ])
    data = _safe_json(resp.content)
    if not isinstance(data, dict):
        return {}
    _apply_date_rules(intent, state.get("text") or "", data, today)
    return data
