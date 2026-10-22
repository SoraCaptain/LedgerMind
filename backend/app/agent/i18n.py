"""Agent reply localization — string catalog, tr() renderer, script fold.

ZH is the source of truth for the key set; EN mirrors it key-for-key
(parity enforced by tests/test_i18n_parity.py, mirroring the frontend
locales precedent in frontend/src/lib/locales). tr() renders a catalog
entry for the turn's language; a missing EN key falls back to the ZH
value in production (never an exception in the user's face) while the
parity test keeps that from ever shipping. A missing ZH key raises —
ZH is the source of truth, so that is always a bug.

Migration is incremental (I18N_DESIGN.md): moving a string = verbatim
copy into ZH + EN twin in the same commit + call site switched to tr().
Strings not yet migrated stay hardcoded zh — EN users see Chinese for
those until their slice lands. Values are .format() templates: literal
braces in a value (JSON samples) must be {{}}-escaped.

fold_script() folds Traditional→Simplified at MATCHING boundaries only
(pin 6) — callers compare folded forms; the user's original text is
never rewritten or echoed folded. The mapping is vendored (no opencc
dependency); initial coverage = menu/answer keyword characters + seeded
entity characters + common diff characters, grown on demand with tests
locking what's delivered.
"""

import structlog

logger = structlog.get_logger()

# list join separator per language (、 vs ", ") for user-entity name lists
LIST_SEP = {"zh": "、", "en": ", "}


def lang_of(state: dict | None) -> str:
    """Reply language for a graph state. Only "en" is special-cased —
    anything else (absent, "zh", garbage) renders Chinese, today's
    behavior (pin 1: header-normalized at the router, two values)."""
    return "en" if (state or {}).get("reply_lang") == "en" else "zh"


ZH: dict[str, str] = {
    # ── record flow: HITL asks (transactions.py) ──
    "txn.ask_amount": "这笔的金额是多少？",
    "txn.ask_account": "用哪个账户付款？（或直接输入其他账户）",
    "txn.ask_to_account": "转入哪个账户？（或直接输入其他账户）",
    # ── record flow: terminal replies ──
    "txn.no_ledger": "你还没有账本。请先创建账本：告诉我名称和货币，例如「创建账本 日常 HKD」",
    "txn.ledger_not_found": "账本 #{ledger_id} 不存在或不属于你，请重试或先切换账本。",
    "txn.record_failed": "记账失败: {error}",
    "txn.rate_fetch_failed": "❌ {error} 这笔没有记录。可带上汇率重发（如「汇率 7.8」）。",
    # ── record flow: success reply ──
    "txn.recorded": "✅ 已记录 {type} · {category} · {amount} {currency}",
    "txn.uncategorized": "未分类",
    "txn.cat_miss_prefix": "分类「{cat_name}」未匹配到，",
    "txn.cat_from_history": "\n{prefix}按历史记为「{category}」（如不对，回复分类名即可修正）",
    "txn.cat_fallback": "\n⚠️ 分类「{cat_name}」未匹配到，已记为「{uncat}」。可用分类：{avail}（回复分类名即可修正）",
    "txn.none_label": "（无）",
    "txn.ledger_switched": "\n🔀 已切换到账本「{name}」（{currency}），之后的记账也在这本",
    "txn.backdate": "\n📅 交易日期 {date}",
    "txn.echo_account": "\n💳 {account}",
    "txn.approx_base": " (≈ {amount} {currency})",
    "txn.dup_warning": "\n⚠️ 与交易 #{tx_id} 疑似重复发送（若确为两笔请忽略）",
    # ── ledger list lines (mismatch switch round) ──
    "txn.ledger_line": "· {name}（{currency}）",
    "txn.ledger_opt_label": "{name}（{currency}）",
    "txn.no_other_ledgers": "·（无其他账本）",
    # ── currency mismatch HITL (txn_flows.py) ──
    "mismatch.menu": (
        "当前账本是 {ledger_currency}，你输入了 {currency}。是要：\n"
        "① 保留 {currency} 记账（给汇率）\n"
        "② 我去查实时汇率给你确认\n"
        "③ 切到其他账本\n"
        "回复 ①/②/③"
    ),
    "mismatch.menu_reask": "请回复 ①/②/③：① 保留 {currency} 记账（给汇率）② 查实时汇率确认 ③ 切到其他账本",
    "mismatch.opt_keep": "① 保留 {currency}（给汇率）",
    "mismatch.opt_rate": "② 查实时汇率确认",
    "mismatch.opt_switch": "③ 切到其他账本",
    "mismatch.opt_confirm": "确认入账",
    "mismatch.opt_cancel": "取消",
    "mismatch.ask_rate": "请输入 {currency}→{ledger_currency} 的汇率：",
    "mismatch.rate_invalid": "请输入有效数字作为汇率：",
    "mismatch.rate_confirm": "{currency}→{ledger_currency} = {rate}。按 {rate} 入账，确认？(yes/no)",
    "mismatch.rate_confirm_today": (
        "{on_date} 当日汇率不可用，今日 {currency}→{ledger_currency} = {rate}。"
        "按 {rate} 入账，确认？或回复 ① 手动给汇率 (yes/no)"
    ),
    "mismatch.rate_unavailable": "无法获取 {currency}→{ledger_currency} 汇率",
    "mismatch.cancelled": "已取消该笔记账。",
    "mismatch.ask_ledger": "切到哪本账本？切好后这笔会自动记入该账本：\n{lines}\n回复账本名即可。",
    "mismatch.ledger_not_found": "没找到账本「{user_answer}」。切到哪本？\n{lines}\n回复账本名即可。",
    # ── account clarify (resolvers.py) ──
    "acct.label": "账户",
    "acct.label_to": "转入账户",
    "acct.ambiguous": "「{name}」匹配到多个{label}：{candidates}。请用完整名称。",
    "acct.none": "你还没有账户。请先创建账户（如「新建账户 支付宝 支付宝 CNY」），然后再记账。",
    "acct.ask": "请告诉我要用哪个{label}。可用账户：{acc_list}",
    "acct.not_found": "未找到{label}「{name}」。{hint_line}可用账户：{acc_list}（可发送「新建账户 {name}」创建）",
    "acct.hint": "你是不是指：{hints}？请用完整名称重试。",
    "acct.more": " …还有{n}个",
}

EN: dict[str, str] = {
    # ── record flow: HITL asks (transactions.py) ──
    "txn.ask_amount": "How much was this?",
    "txn.ask_account": "Which account did you pay from? (or type another account)",
    "txn.ask_to_account": "Which account does it transfer to? (or type another account)",
    # ── record flow: terminal replies ──
    # zh-only keywords in examples (创建账本/新建账户/汇率) are the phrases the
    # parser understands today — EN phrasing of them lands with the input-
    # robustness slice (I18N_DESIGN.md pin 5)
    "txn.no_ledger": (
        "You don't have a ledger yet. Create one first: tell me a name and a "
        "currency, e.g. \"创建账本 Daily HKD\""
    ),
    "txn.ledger_not_found": "Ledger #{ledger_id} doesn't exist or isn't yours — please retry or switch ledger first.",
    "txn.record_failed": "Record failed: {error}",
    "txn.rate_fetch_failed": "❌ {error} Nothing was recorded. Resend with an explicit rate (e.g. \"汇率 7.8\").",
    # ── record flow: success reply ──
    "txn.recorded": "✅ Recorded {type} · {category} · {amount} {currency}",
    "txn.uncategorized": "Uncategorized",
    "txn.cat_miss_prefix": "Category \"{cat_name}\" didn't match, ",
    "txn.cat_from_history": "\n{prefix}recorded as \"{category}\" from your history (reply with a category name to correct it)",
    "txn.cat_fallback": "\n⚠️ Category \"{cat_name}\" didn't match, recorded as \"{uncat}\". Available: {avail} (reply with a category name to correct it)",
    "txn.none_label": "(none)",
    "txn.ledger_switched": "\n🔀 Switched to ledger \"{name}\" ({currency}) — new records will go there too",
    "txn.backdate": "\n📅 Transaction date {date}",
    "txn.echo_account": "\n💳 {account}",
    "txn.approx_base": " (≈ {amount} {currency})",
    "txn.dup_warning": "\n⚠️ Possible duplicate of transaction #{tx_id} (ignore if you really made two)",
    # ── ledger list lines (mismatch switch round) ──
    "txn.ledger_line": "· {name} ({currency})",
    "txn.ledger_opt_label": "{name} ({currency})",
    "txn.no_other_ledgers": "· (no other ledgers)",
    # ── currency mismatch HITL (txn_flows.py) ──
    "mismatch.menu": (
        "The active ledger is {ledger_currency}, you entered {currency}. Do you want to:\n"
        "① Keep {currency} (enter a rate)\n"
        "② I'll fetch the live rate for you to confirm\n"
        "③ Switch to another ledger\n"
        "Reply ①/②/③"
    ),
    "mismatch.menu_reask": "Reply ①/②/③: ① keep {currency} (enter a rate) ② fetch the live rate ③ switch to another ledger",
    "mismatch.opt_keep": "① Keep {currency} (enter a rate)",
    "mismatch.opt_rate": "② Fetch the live rate to confirm",
    "mismatch.opt_switch": "③ Switch to another ledger",
    "mismatch.opt_confirm": "Confirm record",
    "mismatch.opt_cancel": "Cancel",
    "mismatch.ask_rate": "Enter the rate for {currency}→{ledger_currency}:",
    "mismatch.rate_invalid": "Please enter a valid number as the rate:",
    "mismatch.rate_confirm": "{currency}→{ledger_currency} = {rate}. Record at {rate}? (yes/no)",
    "mismatch.rate_confirm_today": (
        "No rate available for {on_date}; today's {currency}→{ledger_currency} = {rate}. "
        "Record at {rate}? Or reply ① to enter a rate manually (yes/no)"
    ),
    "mismatch.rate_unavailable": "Could not fetch the {currency}→{ledger_currency} rate",
    "mismatch.cancelled": "Cancelled — nothing was recorded.",
    "mismatch.ask_ledger": "Which ledger should I switch to? This record will go there:\n{lines}\nReply with a ledger name.",
    "mismatch.ledger_not_found": "No ledger \"{user_answer}\" found. Switch to which?\n{lines}\nReply with a ledger name.",
    # ── account clarify (resolvers.py) ──
    "acct.label": "account",
    "acct.label_to": "transfer-in account",
    "acct.ambiguous": "\"{name}\" matched multiple {label}s: {candidates}. Please use the full name.",
    "acct.none": "You don't have any accounts yet. Please create one first (e.g. \"新建账户 Alipay alipay CNY\"), then record.",
    "acct.ask": "Tell me which {label} to use. Available accounts: {acc_list}",
    # the trailing space separates a rendered hint from "Available" — zh needs
    # none (。 ends the hint); tests lock this
    "acct.not_found": "{label} \"{name}\" not found. {hint_line}Available accounts: {acc_list} (send \"新建账户 {name}\" to create it)",
    "acct.hint": "Did you mean: {hints}? Please retry with the full name. ",
    "acct.more": " …and {n} more",
}


def tr(lang: str, key: str, **fmt) -> str:
    """Render catalog entry `key` in `lang` ("zh"|"en"; anything else
    renders zh). Missing EN key → ZH fallback + warn log (production-safe;
    the parity test makes it a test failure). Missing ZH key → KeyError
    (source of truth must always have it). fmt placeholders are required
    .format() kwargs — a key with placeholders called without them raises,
    which is exactly the bug to surface."""
    template = None
    if lang == "en":
        template = EN.get(key)
        if template is None:
            logger.warning("i18n_en_missing_key_falls_back_to_zh", key=key)
    if template is None:
        template = ZH[key]
    return template.format(**fmt)


# vendored Traditional→Simplified character map (pin 6). Grown on demand —
# extend together with tests/test_script_fold.py coverage, never speculatively.
_FOLD_TABLE = str.maketrans({
    # menu/answer keyword characters (是/否/好/取消/停止/忽略/跳过… are
    # identical in both scripts; only the differing characters are listed)
    "確": "确", "認": "认", "繼": "继", "續": "续", "頁": "页", "補": "补",
    "刪": "删", "編": "编", "輯": "辑", "轉": "转", "過": "过", "換": "换",
    "關": "关", "發": "发", "個": "个", "選": "选", "擇": "择", "項": "项",
    # seeded entity characters (支付宝/現金/八達通/恒生銀行…)
    "寶": "宝", "現": "现", "達": "达", "銀": "银", "儲": "储",
    "恆": "恒", "豐": "丰", "匯": "汇",
    # common conversation/ledger diff characters
    "這": "这", "筆": "笔", "記": "记", "錄": "录", "賬": "账", "戶": "户",
    "對": "对", "幣": "币", "後": "后", "裡": "里", "還": "还", "沒": "没",
    "來": "来", "樣": "样", "麼": "么", "說": "说", "話": "话", "邊": "边",
    "塊": "块", "時": "时", "間": "间", "額": "额", "幾": "几", "點": "点",
    "錢": "钱", "種": "种", "單": "单", "據": "据", "資": "资", "統": "统",
    "計": "计", "無": "无", "為": "为", "與": "与", "從": "从", "應": "应",
    "該": "该", "內": "内", "寫": "写", "類": "类", "別": "别", "讓": "让",
    "辦": "办", "顯": "显", "輸": "输", "錯": "错", "誤": "误", "試": "试",
    "傳": "传", "圖": "图", "張": "张", "貼": "贴", "標": "标", "題": "题",
    "簡": "简", "體": "体", "詳": "详", "細": "细", "總": "总", "結": "结",
    "餘": "余", "詢": "询", "問": "问", "訊": "讯", "銷": "销", "購": "购",
    "車": "车", "飲": "饮", "娛": "娱", "樂": "乐", "醫": "医", "療": "疗",
    "遊": "游", "電": "电", "網": "网", "費": "费", "數": "数",
})


def fold_script(text: str) -> str:
    """Traditional→Simplified fold for MATCHING boundaries only (pin 6):
    callers compare folded forms against folded sets/names; the user's
    original text is never rewritten or echoed folded. Pure function."""
    return (text or "").translate(_FOLD_TABLE)
