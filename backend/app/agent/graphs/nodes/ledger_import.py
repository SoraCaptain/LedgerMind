"""External ledger/bill import (CSV/Excel) — reconcile against recorded txns.

Tabular files route here from parse_statement_node by extension. Stage
machine over the same pending mechanism the PDF statement node uses
(LEDGER_IMPORT_DESIGN.md): parse (deterministic; one LLM column-role call
for unknown schemas) → account mapping (merged ask: 序号=账户名|新建|跳过,
answers persist as account aliases) → ledger per currency → reconcile
report → confirm-gated actions. P4 covers the non-chunked path; chunked
walk and category mapping arrive with P5/P6.

Shared helpers (_parse_actions/_apply_fix/_ledger_ask_for/…) live in
reconcile_common (leaf module) and are imported at top level — statements
still imports this module for the extension bypass, but the old
lazy-import cycle is gone.
"""

from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

import structlog

from app.agent.config import settings as agent_settings
from app.agent.i18n import LIST_SEP, SEP, fold_script, lang_of, tr
from app.agent.graphs.nodes.reconcile_common import (
    _action_round_interrupt,
    _ledger_answer_or_rescan,
    _ledger_ask_for,
    _letter_keys,
    _mixed_ignore_interrupt,
    _num_key,
    _parse_actions,
    _remaining_items,
    _remaining_parts,
    _resolve_statement_ledgers,
    _run_fill_actions,
    _run_fix_actions,
    _validate_fill_keys,
)
from app.agent.graphs.prompts import DIRECTION_GAP_PROMPT, IMPORT_SCHEMA_MAP_PROMPT
from app.agent.graphs.resolvers import _resolve_account
from app.agent.graphs.utils import (
    _compact_answer_separators, _safe_json, merge_resume_fields,
)
from app.agent.local_models import get_text_llm
from app.agent.tools.transactions_tools import _compute_base, _get_session
from app.models.account import Account, AccountType
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.schemas.transaction import normalize_txn_date, to_storage_utc
from app.services.exchange_rate import get_rate_series
from app.services.reconciliation import (
    MatchPair, NormalizedStatement, StmtEntry, entry_label, match_statement,
)
from app.services.tabular_import import (
    CURRENCY_WORDS,
    DIRECTION_WORDS,
    ImportChunk,
    PreparedTabular,
    TabularImportError,
    parse_month_range,
    parse_prepared,
    prepare_tabular,
    schema_map_prompt,
    split_chunks,
)

logger = structlog.get_logger(__name__)

TABULAR_IMPORT_EXTS = frozenset({".csv", ".xlsx", ".xls"})

_WALLET_LABELS = frozenset({"零钱", "零钱通", "微信零钱", "微信钱包", "WeChat Pay HK"})
_CARD_RE = re.compile(r"^(.+)[（(](\d{4})[)）]\s*$")
_ACCOUNT_ANSWER_RE = re.compile(r"^(\d+)\s*[=＝:：]\s*(.+)$")
_ANSWER_RANGE_RE = re.compile(
    r"^(\d+)\s*[-－–—~～〜至到]\s*(\d+)\s*[=＝:：]\s*(.+)$")
_ANSWER_RANGE_MAX_SPAN = 200
_MONTH_ACTION_RE = re.compile(r"^补(\d{4})-(\d{2})$")

# mid-walk account remap:「wechat 对应的是 WechatHK」「wechat=WechatHK」「把X记到Y」
_ACCOUNT_CORRECT_RE = re.compile(
    r"^(?:把\s*)?(.+?)\s*(?:对应的是|对应|应该是|记到|记入|归到|归入|改成|改为|换成|用|是|→|=|＝)\s*(.+)$")

_ALL_SKIP_WORDS = frozenset({"全部跳过", "都跳过", "全部忽略", "都忽略", "都不映射",
                                 "skip all", "ignore all"})

# separator-gated EN create answer: "new:USD" / "new(港币)" — anything that
# would read as an account name starting with "New" stays a map answer
_NEW_ANSWER_RE = re.compile(r"(?i)^new([:：（(].*)$")

# first-round note account scope (§5.4):「仅导入招行的记录」「只导入支付宝和微信」
# — inclusion filter on account labels. Month phrasing stays with
# parse_month_range; digit-only candidates are rejected token-wise below.
_SCOPE_TAIL_NOUNS = "记录|账单|流水|条目|交易|明细|部分|数据"
_SCOPE_NOISE_TAIL = r"(?:就好|就行|而已)?"
_NOTE_SCOPE_RE = re.compile(
    r"(?:仅|只)(?:导入对账|对账|导入)"
    r"(?P<names>[^，,。;；!！?？\n]+?)"
    r"(?:的)?(?:" + _SCOPE_TAIL_NOUNS + r")?" + _SCOPE_NOISE_TAIL +
    r"(?=[，,。;；!！?？\n]|$)"
    r"|(?:仅要?|只要|只有)"
    r"(?P<names2>[^，,。;；!！?？\n]+?)"
    r"(?:的)?(?:" + _SCOPE_TAIL_NOUNS + r"|的)" + _SCOPE_NOISE_TAIL +
    r"(?=[，,。;；!！?？\n]|$)")
_NOTE_SCOPE_SPLIT_RE = re.compile(r"[和及与、,/／+＋]+")
_MONTHISH_RE = re.compile(
    r"^[\d\s.\-－–—~～至到年月日号第季度%％一两二三四五六七八九十〇]+$")
_TOKEN_MONTH_TAIL_RE = re.compile(
    r"的?\d{1,4}(?:年\d{1,2})?(?:[-－–—~～至到]\d{1,4})?月?$")
_TOKEN_NOISE_TAIL_RE = re.compile(r"(?:就好|就行|而已)$")
_TOKEN_TAIL_NOUN_RE = re.compile(r"(?:的)?(?:" + _SCOPE_TAIL_NOUNS + r")$")

_ANSWER_NORM_PROMPT = """你是对账助手的追问答案归一化器。用户面对一个编号清单用自由文本回复，
把回复翻译成严格的 JSON 操作列表，只输出 JSON，形如：
{"ops": [{"op": "map", "index": 3, "value": "招行"},
         {"op": "skip", "index": 2, "to": 4},
         {"op": "create", "index": 1, "value": "新建:USD"}]}
操作含义：map=映射到 value 所指的系统名；skip=跳过（区间用 index+to，
单序号可省 to）；create=新建（value 可省，带修饰时原样保留如 新建:USD）。
规则：
1. 按清单 kind 决定合法操作；名称保持用户原话（含简称），不要改写、翻译或补全。
2. 区间（2-4、2至4）用 index+to 表达；「全部/都/其余/剩下的/除了N」等指代展开成具体序号。
3. 用户没有表达意图的序号不要出现；整体看不懂返回 {"ops": []}。"""

_ANSWER_KIND_HINTS = {
    "account": "本清单合法操作：map（系统账户名原话，如 招行）、"
    "create（可带币种后缀如 新建:USD，原样保留）、skip。",
    "category": "本清单合法操作：map（用户自己的分类名原话）、skip；没有 create。",
    "ledger": "本清单合法操作：map（账本名原话，如 港币本）、create、skip。",
}

_OPS_BY_KIND = {
    "account": frozenset({"map", "create", "skip"}),
    "category": frozenset({"map", "skip"}),
    "ledger": frozenset({"map", "create", "skip"}),
}

_ACTION_OP_PROMPT = """你是对账助手的操作回复归一化器。用户在对账报告的操作轮用自由文本回复，
把回复翻译成严格的 JSON 操作列表，只输出 JSON，形如：
{"ops": [{"op": "record", "index": 1, "to": 3},
         {"op": "fix", "key": "A", "verb": "改"},
         {"op": "fill", "key": "C"},
         {"op": "ignore"},
         {"op": "remap", "label": "wechat", "value": "WechatHK"}]}
操作含义：record=补记序号 index..to 的漏记（单条可省 to）；fix=处理报告里的
字母建议项（verb=改|删|转，可省略由系统按建议定）；fill=按字母补商户；
ignore=忽略本轮全部（不能与其他操作混用）；remap=改支付账户映射
（label=账单里的源标签名，value=系统账户名）。
规则：
1. 「全部/都补/1到3笔/前两笔/除了N」等指代展开成具体序号。
2. 用户没提到的序号/字母不要出现；整体看不懂返回 {"ops": []}。
3. 名称保持用户原话，不要改写。"""

_ACTION_FIX_VERBS = frozenset({"改", "删", "转"})


def _parse_indexed_answers(text: str) -> tuple[dict[int, str], list[str]]:
    """Split a multi-item HITL reply into {序号: 答案} + unmatched tokens.

    Accepts `N=答案` and the range form `N-M=答案`（「1=新建 2-6=跳过」）;
    reversed ranges are swapped, spans beyond _ANSWER_RANGE_MAX_SPAN land
    in the bad list instead of fanning out a huge dict.
    """
    answers: dict[int, str] = {}
    bad: list[str] = []
    for tok in re.split(r"[\s,，、;；]+",
                         _compact_answer_separators((text or "").strip())):
        if not tok:
            continue
        m = _ANSWER_RANGE_RE.match(tok)
        if m is not None:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            if b - a > _ANSWER_RANGE_MAX_SPAN:
                bad.append(tok)
            else:
                for i in range(a, b + 1):
                    answers[i] = m.group(3).strip()
            continue
        m = _ACCOUNT_ANSWER_RE.match(tok)
        if m is not None:
            answers[int(m.group(1))] = m.group(2).strip()
        else:
            bad.append(tok)
    return answers, bad


def _validated_norm_answers(raw: str, n: int) -> dict[int, str]:
    """Fail-closed filter over the normalizer JSON: ordinal must be within
    the asked list, answer a non-empty string (capped at accounts.name's
    varchar(120)); everything else is dropped, never guessed."""
    obj = _safe_json(raw or "")
    if not isinstance(obj, dict):
        return {}
    out: dict[int, str] = {}
    for k, v in obj.items():
        if not (isinstance(k, str) and k.isdigit() and isinstance(v, str)):
            continue
        i = int(k)
        if 1 <= i <= n and v.strip():
            out[i] = v.strip()[:120]
    return out


def _validated_norm_ops(raw: str, kind: str, n: int) -> tuple[dict[int, str], list[str]]:
    """Fail-closed filter over the normalizer's op list (or the legacy flat
    {序号: 答案} object): op must be in the round's menu, ordinals within
    the asked list, values non-empty (capped at 120). Returns the same
    {序号: 答案} the regex layer produces plus notes on dropped entries —
    skipped ops are named, never guessed."""
    obj = _safe_json(raw or "")
    if not isinstance(obj, dict):
        return {}, ["输出不是 JSON 对象"]
    if not isinstance(obj.get("ops"), list):
        return _validated_norm_answers(raw, n), []      # legacy flat schema
    legal = _OPS_BY_KIND.get(kind)
    if legal is None:
        return {}, [f"未知清单类型 {kind}"]
    answers: dict[int, str] = {}
    dropped: list[str] = []
    for entry in obj["ops"]:
        if not isinstance(entry, dict):
            dropped.append("非对象条目")
            continue
        op = entry.get("op")
        idx, to = entry.get("index"), entry.get("to", entry.get("index"))
        value = entry.get("value")
        if op not in legal or not _is_int(idx) or not _is_int(to):
            dropped.append(f"{op}@{idx}")
            continue
        if to < idx:
            idx, to = to, idx
        if not (1 <= idx <= n) or to - idx > _ANSWER_RANGE_MAX_SPAN:
            dropped.append(f"{op}@{idx}-{to}")
            continue
        if op == "map" and not (isinstance(value, str) and value.strip()):
            dropped.append(f"map@{idx} 缺名称")
            continue
        for i in range(idx, min(to, n) + 1):
            if op == "skip":
                answers[i] = "跳过"
            elif op == "create":
                answers[i] = (value.strip()[:120]
                              if isinstance(value, str) and value.strip() else "新建")
            else:
                answers[i] = value.strip()[:120]
    return answers, dropped


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _action_ops_context(payload: dict) -> tuple[str, dict]:
    """L2 context for an actions round: the numbered missing list, the
    fix/fill letter keys and the payment labels (remap targets) — plus the
    kwargs `_validated_action_ops` needs."""
    missing = payload.get("missing") or []
    fixes = payload.get("fixes") or []
    fills = payload.get("fills") or []
    labels = [str(l) for l in list((payload.get("account_map") or {}))
              + list(payload.get("skipped_labels") or []) if l]
    lines: list[str] = []
    if missing:
        lines.append("漏记清单：")
        for i, item in enumerate(missing, 1):
            lines.append(f"{i}. {item.get('date') or ''} "
                         f"{item.get('merchant') or item.get('title') or '?'} "
                         f"{item.get('amount')} {item.get('currency') or ''}")
    if fixes:
        lines.append("建议修正：" + "、".join(
            f"{f['key']}={f.get('detail') or f.get('kind') or ''}" for f in fixes))
    if fills:
        lines.append("可补商户：" + "、".join(str(f.get("key")) for f in fills))
    if labels:
        lines.append("支付账户标签：" + "、".join(labels[:20]))
    return "\n".join(lines), dict(
        n_missing=len(missing),
        fix_keys={f["key"] for f in fixes},
        fill_keys={f.get("key") for f in fills},
        labels=labels)


def _validated_action_ops(raw: str, *, n_missing: int, fix_keys: set,
                          fill_keys: set, labels=()) -> tuple[list[dict], list[str]]:
    """Fail-closed filter over the action-round op list: ordinals within
    the missing list (to clamped), letter keys must exist in the report,
    remap labels canonicalize CI onto the file's own label. Returns
    (validated ops, notes on dropped entries)."""
    obj = _safe_json(raw or "")
    if not isinstance(obj, dict) or not isinstance(obj.get("ops"), list):
        return [], ["输出不是 ops 列表"]
    label_lut = {str(l).lower(): str(l) for l in labels if l}
    out: list[dict] = []
    dropped: list[str] = []
    for e in obj["ops"]:
        if not isinstance(e, dict):
            dropped.append("非对象条目")
            continue
        op = e.get("op")
        if op == "ignore":
            out.append({"op": "ignore"})
        elif op == "record":
            idx, to = e.get("index"), e.get("to", e.get("index"))
            if not _is_int(idx) or not _is_int(to) or not (1 <= idx <= n_missing):
                dropped.append(f"record@{idx}")
            else:
                if to < idx:
                    idx, to = to, idx
                out.append({"op": "record", "index": idx, "to": min(to, n_missing)})
        elif op == "fix":
            key, verb = e.get("key"), e.get("verb")
            if key not in fix_keys or verb not in (None, "", *_ACTION_FIX_VERBS):
                dropped.append(f"fix@{key}")
            else:
                entry = {"op": "fix", "key": key}
                if verb:
                    entry["verb"] = verb
                out.append(entry)
        elif op == "fill":
            if e.get("key") not in fill_keys:
                dropped.append(f"fill@{e.get('key')}")
            else:
                out.append({"op": "fill", "key": e["key"]})
        elif op == "remap":
            label, value = e.get("label"), e.get("value")
            canon = label_lut.get(str(label or "").strip().lower())
            if canon is None or not (isinstance(value, str) and value.strip()):
                dropped.append(f"remap@{label}")
            else:
                out.append({"op": "remap", "label": canon, "value": value.strip()[:120]})
        else:
            dropped.append(str(op))
    return out, dropped


def _action_ops_to_parsed(ops: list[dict]) -> dict:
    """Translate validated L2 ops into the deterministic action parser's
    shape — the executors stay untouched. An ignore mixed with real ops is
    dropped (actions win), mirroring the 「忽略」不能混用 guard."""
    parsed = {"missing": set(), "fixes": {}, "fills": set(), "ignore": False, "bad": []}
    has_action = False
    for o in ops:
        if o["op"] == "record":
            parsed["missing"].update(range(o["index"], o["to"] + 1))
            has_action = True
        elif o["op"] == "fix":
            parsed["fixes"][o["key"]] = o.get("verb", "")
            has_action = True
        elif o["op"] == "fill":
            parsed["fills"].add(o["key"])
            has_action = True
    if not has_action and any(o["op"] == "ignore" for o in ops):
        parsed["ignore"] = True
    return parsed


async def _normalize_action_ops(text: str, payload: dict) -> list[dict]:
    """ONE validated flash call translating a free-text action reply into
    ops. Never raises — failure degrades to the deterministic result."""
    if not (text or "").strip():
        return []
    ctx, kw = _action_ops_context(payload)
    try:
        resp = await get_text_llm(temperature=0.0).ainvoke([
            {"role": "system", "content": _ACTION_OP_PROMPT},
            {"role": "user", "content": f"{ctx}\n\n用户回复：{text}"},
        ])
        ops, dropped = _validated_action_ops(resp.content, **kw)
        if dropped:
            logger.warning("action_norm_ops_dropped", dropped=dropped)
        return ops
    except Exception:
        logger.warning("action_norm_llm_failed")
        return []


async def _normalize_answers_llm(text: str, items: list[str], kind: str) -> dict[int, str]:
    """ONE validated flash call translating a free-text reply into the
    same {序号: 答案} the regex layer produces. Never raises — an API
    failure degrades to the regex result instead of blocking the HITL round."""
    listing = "\n".join(f"{i}. {label}" for i, label in enumerate(items, 1))
    try:
        resp = await get_text_llm(temperature=0.0).ainvoke([
            {"role": "system", "content":
                _ANSWER_NORM_PROMPT + "\n" + _ANSWER_KIND_HINTS[kind]},
            {"role": "user", "content": f"清单：\n{listing}\n\n用户回复：{text}"},
        ])
        answers, dropped = _validated_norm_ops(resp.content, kind, len(items))
        if dropped:
            logger.warning("answer_norm_ops_dropped", kind=kind, dropped=dropped)
        return answers
    except Exception:
        logger.warning("answer_norm_llm_failed", kind=kind)
        return {}


async def _parse_answers(text: str, items: list[str], kind: str,
                         bare_degrade: bool = False) -> tuple[dict[int, str], list[str], bool]:
    """Two-layer answer parsing: regex first (zero cost), then ONE LLM
    normalization pass when tokens remain unmatched or nothing parsed.
    Regex answers win conflicts; returns (answers, bad tokens, llm_used)."""
    answers, bad = _parse_indexed_answers(text)
    if not answers and bad and bare_degrade and len(items) == 1:
        return {1: " ".join(bad)}, [], False      # single question, free answer
    if bad or not answers:
        if not (text or "").strip():
            return answers, bad, False          # empty reply: nothing to normalize
        llm_ans = await _normalize_answers_llm(text, items, kind)
        if llm_ans:
            merged = dict(llm_ans)
            merged.update(answers)
            return merged, bad, True
    return answers, bad, False


# ── account mapping (design §5) ────────────────────────────────────────

def _resolve_one_label(db, label: str, uid: int, accounts: list[Account],
                        lang: str = "zh"):
    """Auto-resolution only — anything ambiguous returns a reason to ask."""
    if "不计入" in label:
        off = [a for a in accounts if a.off_book
               and (a.name.lower() == label.lower()
                    or label in [x.lower() for x in (a.aliases or [])])]
        if len(off) == 1:
            return off[0], None
        return None, tr(lang, "imp.reason_no_offbook")

    # an explicit user alias beats number ambiguity — the user already
    # told us once which account this label is
    alias_hit = [a for a in accounts
                 if label.lower() in [x.lower() for x in (a.aliases or [])]]
    if len(alias_hit) == 1:
        return alias_hit[0], None

    m = _CARD_RE.match(label)
    if m:
        last4 = m.group(2)
        by_no = [a for a in accounts if a.number and _num_key(a.number).endswith(last4)]
        if len(by_no) == 1:
            return by_no[0], None
        if len(by_no) > 1:
            return None, tr(lang, "imp.reason_dup_last4", n=len(by_no), last4=last4)
        return None, tr(lang, "imp.reason_no_last4")

    acc = _resolve_account(db, label, uid)[0]
    if acc is not None:
        return acc, None
    return None, tr(lang, "imp.reason_no_same_name")


def _label_currencies(statement) -> dict[str | None, str]:
    """Mode currency per account label (§5.2). In a multi-currency export the
    file-wide mode says nothing about a label whose rows are all HKD — a
    新建 account takes its own label's mode, never the file's."""
    counts: dict[str | None, dict[str, int]] = {}
    for e in (*statement.entries, *statement.excluded):
        if e.currency:
            per = counts.setdefault(e.raw.get("account_label"), {})
            per[e.currency] = per.get(e.currency, 0) + 1
    return {label: max(per, key=per.get) for label, per in counts.items()}


def _create_currency_from_answer(ans: str, default: str, lang: str = "zh") -> tuple[str, str | None]:
    """Optional currency on a 新建 answer: `新建:USD` / `新建(港币)`, freely
    combinable with (不计入). With a separator the word must resolve (any
    3-letter ISO code or a known 币词) — an explicit currency we can't parse
    errors instead of guessing. A bare suffix is honored only when it is a
    known 币词 (新建美元 → USD); anything else keeps the suggested default."""
    rest = ans[len("新建"):].replace("不计入", "").strip().rstrip("()（）")
    m = re.search(r"[（(:：]\s*([^（()）：：]+?)\s*[）)]?\s*$", rest)
    if m is None:
        bare = rest.strip("（）()：:，,、 ")
        return CURRENCY_WORDS.get(bare) or CURRENCY_WORDS.get(bare.upper()) or default, None
    word = m.group(1).strip()
    resolved = CURRENCY_WORDS.get(word) or CURRENCY_WORDS.get(word.upper())
    if resolved is None and re.fullmatch(r"[A-Za-z]{3}", word):
        resolved = word.upper()
    if resolved is None:
        return None, tr(lang, "imp.err_currency_unparsed", ans=ans, word=word)
    return resolved, None


def _create_account_for_label(db, uid: int, label: str, currency: str,
                              off_book: bool = False) -> Account:
    """Suggested defaults for 新建 answers (design §5.2) — wallets become
    wechat-type, cards store the last-4 for future number matches, and the
    full source label rides along as an alias."""
    name, atype, number = label, AccountType.other, None
    m = _CARD_RE.match(label)
    if label in _WALLET_LABELS:
        atype = AccountType.wechat
    elif m:
        name = m.group(1).strip()
        atype = AccountType.credit_card if "信用卡" in label else AccountType.savings_card
        number = m.group(2)
    acc = Account(
        user_id=uid, name=name, type=atype, default_currency=currency or "CNY",
        aliases=[label], number=number, off_book=off_book or "不计入" in label,
    )
    db.add(acc)
    db.commit()
    db.refresh(acc)
    return acc


def _persist_alias(db, account: Account, label: str) -> None:
    """A user's mapping is knowledge only they have — store it so the next
    import resolves this label silently (mirrors categories.aliases, P5)."""
    existing = [str(x) for x in (account.aliases or [])]
    if label not in existing and label.lower() not in (x.lower() for x in existing):
        account.aliases = existing + [label]
        db.commit()


def _labels_with_counts(result) -> dict[str | None, int]:
    counts: dict[str | None, int] = {}
    for e in result.statement.entries:
        label = e.raw.get("account_label")
        counts[label] = counts.get(label, 0) + 1
    for e in result.statement.excluded:
        # neutral rows carry labels too — the mapping must cover them for the
        # P6 transfer pairing, and a user's 跳过 must be remembered
        label = e.raw.get("account_label")
        counts[label] = counts.get(label, 0) + 1
    return counts


def _note_scope_names(text: str) -> list[str] | None:
    """Account names from a first-round note («仅导入招行和零钱的记录»).

    None when the note carries no account-scope phrasing — month notes
    («只对5-7月») land here and are rejected token-wise: they belong to
    parse_month_range. Verbless forms («只要零钱的») need an explicit
    的/tail so ordinary sentences can't misfire.
    """
    m = _NOTE_SCOPE_RE.search(text or "")
    if m is None:
        return None
    raw = (m.group("names") or m.group("names2") or "").strip()
    names: list[str] = []
    for tok in _NOTE_SCOPE_SPLIT_RE.split(raw):
        tok = tok.strip().strip("「」『』“”\"'的").strip()
        # layered tail peel to a fixpoint — a particle can sit between name
        # and tail (「…的记录吧」) and tails can stack (「…的5-7月记录吧」)
        prev = None
        while prev != tok:
            prev = tok
            tok = tok.rstrip("吧啊呢呀嘛哈了")
            tok = _TOKEN_MONTH_TAIL_RE.sub("", tok)
            tok = _TOKEN_NOISE_TAIL_RE.sub("", tok)
            tok = _TOKEN_TAIL_NOUN_RE.sub("", tok)
            tok = tok.strip("的").strip()
        if not tok or len(tok) > 30 or _MONTHISH_RE.fullmatch(tok):
            continue
        names.append(tok)
    return names or None


def _apply_note_account_scope(db, uid: int, names: list[str], result,
                              accounts: list[Account], lang: str = "zh") -> dict:
    """Pre-skip labels outside the mentioned accounts, exactly as a 跳过
    answer in the merged ask would. A label is kept when it names the
    account textually (CI contains either way / equal card last-4) or
    resolves to one of the named accounts; the None label (no account
    column) is never silently dropped. A note naming nothing present in
    the file applies nothing — fail open, the ask proceeds unfiltered."""
    name_accs: dict[str, Account] = {}
    name_issues: dict[str, str] = {}
    for name in names:
        acc, reason = _resolve_account(db, name, uid)
        if acc is not None:
            name_accs[name] = acc
        elif reason == "ambiguous":
            name_issues[name] = tr(lang, "imp.scope_ambiguous", name=name)
    name_ids = {a.id for a in name_accs.values()}

    def _last4(s: str | None) -> str | None:
        m = _CARD_RE.match(s or "")
        return m.group(2) if m else None

    label_counts = _labels_with_counts(result)
    keep: set[str] = set()
    matched: set[str] = set()
    for label in label_counts:
        if label is None:
            continue
        low = label.lower()
        n4 = _last4(label)
        for name in names:
            if name.lower() in low or low in name.lower() \
                    or (n4 and n4 == _last4(name)):
                keep.add(label)
                matched.add(name)
        if label not in keep:
            acc, _r = _resolve_one_label(db, label, uid, accounts)
            if acc is not None and acc.id in name_ids:
                keep.add(label)
                matched.update(n for n, a in name_accs.items() if a.id == acc.id)

    applied = [n for n in names if n in matched]
    warn = []
    for name in names:
        if name in matched:
            continue
        if name in name_issues:
            warn.append(name_issues[name])
        elif name in name_accs:
            warn.append(tr(lang, "imp.scope_not_in_file", name=name))
        else:
            warn.append(tr(lang, "imp.scope_unresolved", name=name))
    skip = [l for l in label_counts if l is not None and l not in keep] \
        if applied else []
    return {"applied": applied, "warn": warn, "skip": skip}


def _ask_accounts_interrupt(unresolved: list[tuple[str | None, int, str]],
                            accounts: list[Account], asked: int, carry: dict,
                            label_currencies: dict[str | None, str],
                            fallback_currency: str, lang: str = "zh") -> dict:
    lines = [tr(lang, "imp.ask_accounts_header", n=len(unresolved))]
    options: list[dict] = []
    for i, (label, count, reason) in enumerate(unresolved, 1):
        shown = label if label else tr(lang, "imp.no_col_label")
        bits = [reason] if reason else []
        if label:
            # the currency a 新建 would get — confirmed here, overrideable inline
            bits.append(tr(lang, "imp.new_currency",
                           cur=label_currencies.get(label) or fallback_currency))
        sep = SEP[lang]
        suffix = f"（{sep.join(bits)}）" if bits else ""
        lines.append(tr(lang, "imp.account_line", i=i, shown=shown,
                        count=count, suffix=suffix))
        if len(options) < 3 and label:
            options.append({"label": tr(lang, "imp.opt_new_i", i=i),
                            "value": f"{i}=新建"})
    for a in accounts[:6 - len(options)]:
        options.append({"label": a.name, "value": a.name})
    lines.append(tr(lang, "imp.ask_accounts_guide"))
    carry["stage"] = "account_map"
    carry["unresolved_labels"] = unresolved
    return {
        "intent": "parse_statement",
        "asked_count": asked + 1,
        "preliminary_data": carry,
        "pending_interrupt_reason": "\n".join(lines),
        "interrupt_payload": {"options": options},
    }


async def _apply_account_answers(db, uid: int, text: str, unresolved,
                                 label_currencies: dict[str | None, str],
                                 fallback_currency: str,
                                 account_map: dict, skipped: list, created: list,
                                 lang: str = "zh") -> list[str]:
    """Parse answer tokens against the numbered unresolved labels — regex
    `N=答案`/`N-M=答案` first, one LLM normalization pass for free text.

    Returns error strings; mutates account_map/skipped/created. A single
    unresolved item also accepts the bare answer (button clicks land here).
    """
    errors: list[str] = []
    if fold_script((text or "").strip()).lower() in _ALL_SKIP_WORDS:
        skipped.extend(label for label, _c, _r in unresolved)
        return []
    labels = [label or "（无账户列）" for label, _c, _r in unresolved]
    answers, bare, llm_used = await _parse_answers(text, labels, "account", bare_degrade=True)

    for i, (label, _count, _reason) in enumerate(unresolved, 1):
        ans = answers.get(i)
        if ans is None:
            continue
        if ans in ("跳过", "忽略", "skip", "ignore"):
            skipped.append(label)
            continue
        # bare "new" = default-currency create; an inline currency rides the
        # zh 新建X form or the separator-gated EN "new:XXX" (ungated it shadows "New X" names)
        new_m = _NEW_ANSWER_RE.match(ans) if not ans.startswith("新建") else None
        if ans.startswith("新建") or ans.lower() == "new" or new_m:
            cur_src = ans if ans.startswith("新建") else ("新建" + new_m.group(1) if new_m else "")
            cur, cur_err = _create_currency_from_answer(cur_src, lang=lang,
                default=label_currencies.get(label) or fallback_currency)
            if cur_err:
                errors.append(cur_err)
                continue
            off_book = "不计入" in ans or "off-book" in ans.lower() or "offbook" in ans.lower()
            account_map[label] = _create_account_for_label(
                db, uid, label, cur, off_book=off_book).id
            created.append(label)
            continue
        acc = _resolve_account(db, ans, uid)[0]
        if acc is None:
            errors.append(tr(lang, "imp.err_not_your_account", ans=ans))
            continue
        account_map[label] = acc.id
        if label:
            _persist_alias(db, acc, label)
    if not answers:
        errors.append(tr(lang, "imp.err_answer_format"))
    elif bare and not llm_used:
        errors.append(tr(lang, "imp.err_unparsed_prefix",
                         tokens=LIST_SEP[lang].join(bare)))
    return errors


# ── main flow ──────────────────────────────────────────────────────────

async def _complete_direction_map(llm, prepared: PreparedTabular, mapping: dict) -> dict:
    """Complete direction_map once the column roles are known: values the
    schema mapping left unmapped (the 3-row sample can't show rare ones)
    resolve against DIRECTION_WORDS first — zero LLM for known tokens;
    only dictionary-unknown values get ONE classification call. Values
    the LLM refuses (null / non-direction) stay unmapped and their rows
    keep parking in 未核对 — by design, not as an error. Distinct values
    are capped at 20 per call (the tail keeps parking)."""
    di = mapping["direction_col"]
    unseen: list[str] = []
    for row in prepared.data_rows:
        v = str(row[di]).strip() if di < len(row) and row[di] is not None else ""
        if v and v not in mapping["direction_map"] and v not in unseen:
            unseen.append(v)
    for v in unseen:
        d = DIRECTION_WORDS.get(v) or DIRECTION_WORDS.get(v.lower())
        if d:
            mapping["direction_map"][v] = d
    unseen = [v for v in unseen if v not in mapping["direction_map"]]
    if not unseen:
        return mapping
    asked = unseen[:20]
    resp = await llm.ainvoke([
        {"role": "system", "content": DIRECTION_GAP_PROMPT.format(
            values="、".join(asked))},
    ])
    answers = _safe_json(resp.content or "")
    if isinstance(answers, dict):
        for v in asked:
            d = answers.get(v)
            if d in ("income", "expense"):
                mapping["direction_map"][v] = d
    return mapping


async def import_ledger_node(state: dict) -> dict:
    data = merge_resume_fields(state)
    stage = data.get("stage")
    lang = lang_of(state)
    if stage == "import_actions":
        return await _execute_actions(state, data)

    uid = state.get("user_id")
    asked = state.get("asked_count", 0)

    # ── parse (parked across rounds — a re-run would repeat the LLM call) ──
    result = data.get("parse_result")
    # first round: the user's note; later rounds: the parked value — the
    # text is now an answer to a question, not a note (P6 parses ranges)
    source_note = (data.get("source_note") or (state.get("text") or "")).strip()
    if result is None:
        # the routing caller (parse_statement_node) already validated the
        # path against UPLOAD_DIR and handed us the real path
        real = state.get("file_path") or ""
        try:
            prepared = prepare_tabular(real, max_rows=agent_settings.import_max_rows,
                                       lang=lang)
            mapping = None
            if not prepared.is_wechat:
                llm = get_text_llm(temperature=0.0)
                resp = await llm.ainvoke([
                    {"role": "system", "content": IMPORT_SCHEMA_MAP_PROMPT},
                    {"role": "user", "content": schema_map_prompt(prepared)},
                ])
                from app.services.tabular_import import _validate_schema_mapping
                mapping = _validate_schema_mapping(
                    _safe_json(resp.content) or {},
                    prepared.headers, prepared.data_rows)
                if mapping is not None:
                    mapping = await _complete_direction_map(llm, prepared, mapping)
            source = "微信支付" if prepared.is_wechat else \
                os.path.splitext(os.path.basename(real))[0]
            result = parse_prepared(prepared, mapping, source, lang=lang)
        except TabularImportError as exc:
            return {"reply": str(exc), "intent": "parse_statement"}
        result.source_note = source_note   # 附言 first-round only (range parse is P6)
        # the note's month range gates every mapping stage, not just the
        # chunk walk — out-of-range labels never reach the account ask
        span0 = (result.statement.period_start, result.statement.period_end)
        if span0[0] and span0[1]:
            note_months, _err = parse_month_range(source_note, span0, lang)
            if note_months:
                result.statement = _filter_statement_months(
                    result.statement, note_months)
                if not result.statement.entries and not result.statement.excluded:
                    rng = note_months[0] if len(note_months) == 1 \
                        else f"{note_months[0]}~{note_months[-1]}"
                    return {"reply": tr(lang, "imp.note_range_empty", range=rng),
                            "intent": "parse_statement"}

    statement = result.statement
    if not statement.entries and not statement.excluded:
        return {"reply": tr(lang, "imp.no_rows"), "intent": "parse_statement"}

    db = _get_session()
    try:
        accounts = db.query(Account).filter(
            Account.user_id == uid, Account.off_book.is_(False)).order_by(Account.id).all()
        all_accounts = accounts + db.query(Account).filter(
            Account.user_id == uid, Account.off_book.is_(True)).all()

        # ── account mapping (merged ask, design §5.2) ──
        account_map: dict = dict(data.get("account_map") or {})
        skipped_labels: list = list(data.get("skipped_labels") or [])
        created_labels: list = list(data.get("created_labels") or [])
        mapped_provenance: dict = dict(data.get("mapped_provenance") or {})
        file_currency = _dominant_currency(statement)
        label_currencies = _label_currencies(statement)

        def _mapping_carry() -> dict:
            """Base carry every walk interrupt parks: the parsed result plus
            the account-mapping state. Round asks layer their stage keys on
            top with dict-union; fresh dict per call so the ask helpers can
            mutate their copy (stage cursor etc.) in place."""
            return {
                "parse_result": result, "account_map": account_map,
                "skipped_labels": skipped_labels, "created_labels": created_labels,
                "mapped_provenance": mapped_provenance, "source_note": source_note,
            }

        # ── note account scope (§5.4): the first-round 附言 «仅导入X»
        # pre-skips labels outside the named accounts, so the merged ask
        # only covers what the user asked for. Once per parse: mid-walk
        # remap redos re-enter stage-less, so the note_scope marker on the
        # parse result — not the stage — guarantees no double apply. ──
        if stage is None and getattr(result, "note_scope", None) is None:
            names = _note_scope_names(source_note)
            if names:
                scope = _apply_note_account_scope(
                    db, uid, names, result, all_accounts, lang)
                skipped_labels.extend(scope["skip"])
                result.note_scope = {"applied": scope["applied"],
                                     "warn": scope["warn"]}

        if stage == "account_map":
            carry_unresolved = data.get("unresolved_labels") or []
            errors = await _apply_account_answers(
                db, uid, (state.get("text") or ""), carry_unresolved,
                label_currencies, file_currency,
                account_map, skipped_labels, created_labels, lang)
            for label in created_labels:
                mapped_provenance[label] = "created"
            for label in account_map:
                if label not in mapped_provenance:
                    mapped_provenance[label] = "mapped"
            if errors:
                unresolved = _recompute_unresolved(db, uid, _labels_with_counts(result),
                                                   account_map, skipped_labels, all_accounts,
                                                   mapped_provenance, lang)
                if asked < 3:
                    interrupt = _ask_accounts_interrupt(
                        unresolved, accounts, asked, _mapping_carry(),
                        label_currencies, file_currency, lang)
                    reason = interrupt["pending_interrupt_reason"]
                    interrupt["pending_interrupt_reason"] = reason + "\n❌ " + "；".join(errors)
                    return _annotate_note_scope(interrupt, result, lang)

        unresolved = _recompute_unresolved(db, uid, _labels_with_counts(result),
                                           account_map, skipped_labels, all_accounts,
                                           mapped_provenance, lang)
        if unresolved and asked < 3:
            return _annotate_note_scope(_ask_accounts_interrupt(
                unresolved, accounts, asked, _mapping_carry(),
                label_currencies, file_currency, lang), result, lang)
        # unresolved remains (gave up) → those labels' entries surface as 未核对

        # ── category mapping (design §6): exact name passthrough → one LLM
        # proposal (validated) → one confirm round; persists as aliases ──
        category_map: dict = dict(data.get("category_map") or {})
        proposals = data.get("category_proposals")
        if stage == "category_map":
            errors = await _apply_category_answers(
                db, uid, (state.get("text") or ""),
                data.get("category_proposals") or [], category_map, lang)
            proposals = None      # consumed this round
            if errors and asked < 3:
                ask = _ask_categories_interrupt(
                    data.get("category_proposals") or [], asked,
                    _mapping_carry() | {"category_map": category_map}, lang)
                ask["pending_interrupt_reason"] += "\n❌ " + "；".join(errors)
                return ask
            # over-threshold or clean: unanswered proposals stay unmapped
        elif proposals is None and any(e.raw.get("category") for e in statement.entries):
            categories = db.query(Category).filter(Category.user_id == uid).all()
            direct, proposals = await _build_category_proposals(
                statement, categories, get_text_llm, settled=category_map)
            category_map.update(direct)

        if proposals and asked < 3:
            return _ask_categories_interrupt(
                proposals, asked, _mapping_carry() | {"category_map": category_map}, lang)

        # ── source-ledger mapping (user-confirmed): the source app's own
        # ledger column outranks currency resolution ──
        source_ledger_map: dict = dict(data.get("source_ledger_map") or {})
        skipped_ledgers: list = list(data.get("skipped_ledgers") or [])
        created_ledgers: list = list(data.get("created_ledgers") or [])
        all_ledgers = db.query(Ledger).filter(Ledger.owner_id == uid).all()

        def _settled_carry() -> dict:
            """Carry with every mapping round settled (category + source
            ledger) — the shape all post-ledger-map interrupts and the chunk
            walk park. The [] category_proposals sentinel marks that round
            consumed: resume must not rebuild it via LLM."""
            return _mapping_carry() | {
                "category_map": category_map, "category_proposals": [],
                "source_ledger_map": source_ledger_map,
                "skipped_ledgers": skipped_ledgers, "created_ledgers": created_ledgers,
            }
        if stage == "ledger_map":
            carry_unresolved = data.get("ledger_unresolved") or []
            errors = await _apply_ledger_answers(
                db, uid, (state.get("text") or ""), carry_unresolved, statement,
                source_ledger_map, skipped_ledgers, created_ledgers, lang)
            if errors and asked < 3:
                # recompute what is STILL unresolved — an item answered in
                # this round (e.g. 新建 succeeded) must not be re-listed
                still = [(src, c) for src, c in _source_ledgers_with_counts(statement).items()
                         if src not in source_ledger_map and src not in skipped_ledgers
                         and _resolve_one_ledger(src, all_ledgers) is None]
                if still:
                    ask = _ask_ledgers_interrupt(still, all_ledgers, asked,
                                                  _settled_carry(), lang)
                    ask["pending_interrupt_reason"] += "\n❌ " + "；".join(errors)
                    return ask
        ledger_unresolved = []
        for src, count in _source_ledgers_with_counts(statement).items():
            if src in source_ledger_map or src in skipped_ledgers:
                continue
            hit = _resolve_one_ledger(src, all_ledgers)
            if hit is not None:
                source_ledger_map[src] = hit.id
            else:
                ledger_unresolved.append((src, count))
        if ledger_unresolved and asked < 3:
            return _ask_ledgers_interrupt(ledger_unresolved, all_ledgers, asked,
                                          _settled_carry(), lang)
        # gave up / skipped → those entries fall back to currency resolution

        # ── ledger per currency (fallback for entries without a mapped
        # source ledger — reuses the PDF path's resolution + ask) ──
        ledgers: dict = dict(data.get("ledgers") or {})
        currencies = sorted(c for c in {e.currency for e in statement.entries
                                        if e.currency
                                        and e.raw.get("ledger") not in source_ledger_map}
                           if c not in ledgers)
        wechat_ask = (statement.doc_type == "wechat_bill" and currencies
                      and stage != "ledger")
        if stage == "ledger":
            pending = data.get("pending_currency")
            answered = _ledger_answer_or_rescan(
                db, uid, (state.get("text") or "").strip(), pending)
            if answered is not None and pending:
                ledgers[pending] = answered.id
            remaining = [c for c in (data.get("pending_currencies") or []) if c not in ledgers]
            if answered is None or remaining:
                if asked >= 3:
                    return {"reply": tr(lang, "imp.ledger_giveup"),
                            "intent": "parse_statement"}
                interrupt = _ledger_ask_for(db, uid, remaining or [pending], lang)
                carry = dict(data)
                if remaining:
                    carry["pending_currency"] = remaining[0]
                carry["ledgers"] = ledgers
                interrupt["asked_count"] = asked + 1
                interrupt["preliminary_data"] = carry
                return interrupt
        elif currencies:
            # user rule: a WeChat bill always ASKS which ledger — even when
            # only one same-currency ledger exists, the source file says
            # nothing about ledger intent (still gives up past the threshold
            # like every other ask round)
            if wechat_ask and asked >= 3:
                return {"reply": tr(lang, "imp.ledger_giveup"),
                        "intent": "parse_statement"}
            if wechat_ask:
                ask = _ledger_ask_for(db, uid, currencies[:1], lang)
            else:
                resolved, ask = _resolve_statement_ledgers(db, uid, currencies, lang)
                ledgers.update(resolved)
            if ask is not None:
                pending_all = [c for c in currencies if c not in ledgers] or [currencies[0]]
                ask["asked_count"] = asked + 1
                ask["preliminary_data"] = _settled_carry() | {
                    "stage": "ledger", "ledgers": ledgers,
                    "pending_currencies": pending_all, "pending_currency": pending_all[0],
                }
                return ask

        # ── chunking (design §7): big files walk block by block ──
        base_carry = _settled_carry() | {"ledgers": ledgers}
        span = (statement.period_start, statement.period_end)
        note_months = None
        if span[0] and span[1]:
            note_months, _err = parse_month_range(source_note or "", span, lang)

        granularity = data.get("chunk_granularity")
        if stage == "chunk_size":
            months, err = parse_month_range((state.get("text") or ""), span, lang) \
                if span[0] else (None, None)
            if err:
                ask = _ask_chunk_granularity(span, asked, base_carry, err, lang)
                if ask is not None:
                    return ask
                granularity = "month"      # gave up asking — default granularity
                base_carry["chunk_granularity"] = "month"
            if months:
                base_carry["chunk_months"] = months
            elif "季" in (state.get("text") or "") or (state.get("text") or "").strip().lower() in ("quarter", "quarterly", "q"):
                granularity = "quarter"
                base_carry["chunk_granularity"] = "quarter"
            else:
                granularity = "month"
                base_carry["chunk_granularity"] = "month"
        elif note_months:
            base_carry["chunk_months"] = note_months

        base_carry["chunk_granularity"] = granularity or data.get("chunk_granularity")
        chunk_months = base_carry.get("chunk_months") or data.get("chunk_months")
        needs_chunks = (len(statement.entries) > agent_settings.import_chunk_trigger_rows
                        and not chunk_months)
        if needs_chunks and granularity is None and span[0] and span[1]:
            ask = _ask_chunk_granularity(span, asked, base_carry, lang=lang)
            if ask is not None:
                return ask
            granularity = "month"      # gave up asking — default granularity
            base_carry["chunk_granularity"] = "month"

        if chunk_months:
            # explicit range → month chunks, chronological order (design §7)
            chunks = [c for c in split_chunks(statement.entries, statement.excluded, "month")
                      if c.key in set(chunk_months)]
            chunks.sort(key=lambda c: c.key)
        elif needs_chunks:
            chunks = list(reversed(split_chunks(
                statement.entries, statement.excluded, granularity or "month")))
        else:
            chunks = None   # single pass, whole file

        if chunks is not None:
            base_carry["chunk_keys"] = [c.key for c in chunks]
            base_carry["chunk_index"] = data.get("chunk_index", 0) if stage != "chunk_size" else 0
            base_carry["chunk_stats"] = data.get("chunk_stats") or {
                "recorded": 0, "fixed": 0, "filled": 0, "skipped_blocks": []}
            if stage == "chunk_nav":
                return _advance_chunks(db, uid, result, base_carry,
                                       (state.get("text") or ""), asked, lang)
            chunk_map = {c.key: c for c in chunks}
            return _advance_chunks(db, uid, result, base_carry, None, asked,
                                   lang, chunk_map=chunk_map)

        # small file: an explicit range filters entries even without chunking
        if note_months and span[0]:
            statement = _filter_statement_months(statement, note_months)

        return _report_and_park(
            db, uid, result, account_map, skipped_labels, created_labels,
            mapped_provenance, ledgers, asked, category_map,
            source_ledger_map, skipped_ledgers, created_ledgers, lang=lang)
    finally:
        db.close()


def _dominant_currency(statement) -> str:
    counts: dict[str, int] = {}
    for e in statement.entries:
        if e.currency:
            counts[e.currency] = counts.get(e.currency, 0) + 1
    return max(counts, key=counts.get) if counts else "CNY"


def _recompute_unresolved(db, uid, label_counts, account_map, skipped_labels,
                           accounts, provenance, lang: str = "zh"):
    """Auto-resolution fills account_map in place (provenance="auto");
    everything else stays unresolved with a reason to ask."""
    unresolved = []
    for label, count in label_counts.items():
        if label in account_map or label in skipped_labels:
            continue
        if label is None:
            unresolved.append((label, count, tr(lang, "imp.reason_no_col")))
            continue
        acc, reason = _resolve_one_label(db, label, uid, accounts, lang)
        if acc is not None:
            account_map[label] = acc.id
            provenance[label] = "auto"
        else:
            unresolved.append((label, count, reason))
    return unresolved


# ── report + payload (design §9) ───────────────────────────────────────

def _note_scope_lines(result, lang: str = "zh") -> list[str]:
    """Render lines for a first-round 附言 account scope — rides the parse
    result through every pending round, so chunked re-renders keep it.
    Warn strings were rendered at parse time in the flow's (sticky)
    language."""
    scope = getattr(result, "note_scope", None) or {}
    lines = []
    if scope.get("applied"):
        lines.append(tr(lang, "imp.scope_applied",
                        names=LIST_SEP[lang].join(scope["applied"])))
    lines.extend("⚠️ " + w for w in scope.get("warn") or [])
    return lines


def _annotate_note_scope(ask: dict, result, lang: str = "zh") -> dict:
    extra = _note_scope_lines(result, lang)
    if extra:
        ask["pending_interrupt_reason"] = \
            (ask.get("pending_interrupt_reason") or "") + "\n" + "\n".join(extra)
    return ask


# step/last/jump words for the import report pager; EN twins ride along
# (pin 4) — _page_nav_request compares on the folded, lowercased text
_CHUNK_STOP_WORDS = frozenset({"停", "停止", "到此为止", "结束", "stop", "end"})

_PAGE_NAV_STEPS = {
    "下页": 1, "下一页": 1, "上页": -1, "上一页": -1,
    "next": 1, "next page": 1, "previous": -1, "previous page": -1,
    "prev": -1, "prev page": -1,
}
_PAGE_NAV_LAST = ("末页", "尾页", "last", "last page")
_PAGE_JUMP_RE = re.compile(r"^(?:第(\d+)页|page\s+(\d+))$", re.IGNORECASE)


def _missing_pages(missing: list) -> int:
    """Page count for a missing list at the configured page size."""
    size = max(1, agent_settings.import_page_size)
    return max(1, -(-len(missing) // size))


UNCERTAIN_LIST_MAX = 8   # 未核对 itemized head; tail collapses to …另有 N 笔


def _entry_display_label(e: StmtEntry, lang: str = "zh") -> str:
    """Report label — a 分类-only export row (no counterparty column,
    empty 备注) carries its only row semantics in the source category."""
    return entry_label(e, (e.raw.get("category") or "").strip() or tr(lang, "imp.no_merchant"))


def _missing_page_lines(missing: list[dict], page: int | None = None,
                        lang: str = "zh") -> tuple[list[str], int, int]:
    """One page of the missing list — global 1-based indices, so replies
    composed on any page（「1 3-5」/「本页全补」展开）address the same payload.
    An empty list renders nothing (a fixes-only park must not show a
    "漏记 0 笔" header)."""
    if not missing:
        return [], 1, 1
    size = max(1, agent_settings.import_page_size)
    pages = _missing_pages(missing)
    page = min(max(1, page or 1), pages)
    lo, hi = (page - 1) * size, min(page * size, len(missing))
    if pages > 1:
        lines = [tr(lang, "imp.missing_paged_header", n=len(missing), page=page, pages=pages)]
    else:
        lines = [tr(lang, "imp.missing_header", n=len(missing))]
    for i in range(lo, hi):
        it = missing[i]
        d = it.get("date")
        when = d[5:10] if d else "?"
        account = f" → {it['account_name']}" if it.get("account_name") else ""
        lines.append(tr(lang, "imp.missing_line", i=i + 1, when=when,
                        line=it.get("line") or tr(lang, "imp.no_merchant"),
                        amount=it.get("amount"),
                        currency=it.get("currency") or "?", account=account))
    if pages > 1:
        bits = []
        if page < pages:
            bits.append(tr(lang, "imp.nav_next", lo=hi + 1,
                           hi=min(hi + size, len(missing))))
        if page > 1:
            bits.append(tr(lang, "imp.nav_prev"))
        sep = ", " if lang == "en" else "，"
        lines.append("  …" + sep.join(bits) + tr(lang, "imp.nav_month_hint"))
    return lines, page, pages


def _page_nav_request(text: str, payload: dict) -> int | None:
    """A solo navigation token → requested page; None for anything else
    (actions, remaps, prose). Trailing sentence punctuation is tolerated
    (「下页。」via the gate path). Step words floor at 1; caller clamps."""
    text = fold_script((text or "").strip().rstrip("。！？!?,，、."))
    low = text.lower()
    cur = payload.get("page") or 1
    if low in _PAGE_NAV_STEPS:
        return max(1, cur + _PAGE_NAV_STEPS[low])
    if low in ("首页", "first", "first page"):
        return 1
    if low in _PAGE_NAV_LAST:
        return _missing_pages(payload.get("missing") or [])
    m = _PAGE_JUMP_RE.match(low)
    if m:
        return int(m.group(1) or m.group(2))
    return None


def _page_options(page: int, pages: int, lang: str = "zh") -> list[dict]:
    """Quick-action buttons for a parked import_actions round."""
    opts = []
    if pages > 1:
        opts.append({"label": tr(lang, "rc.opt_this_page"), "value": "本页全补"})
        if page > 1:
            opts.append({"label": tr(lang, "rc.opt_prev_page"), "value": "上页"})
        if page < pages:
            opts.append({"label": tr(lang, "rc.opt_next_page"), "value": "下页"})
    opts += [{"label": tr(lang, "rc.opt_all_label"), "value": "全部补记"},
             {"label": tr(lang, "rc.opt_ignore_label"), "value": "忽略"}]
    return opts


def _repark_page(payload: dict, requested: int, asked: int,
                 lang: str = "zh") -> dict:
    """Re-display the parked report at another page — same payload, page
    cursor moved. Navigation is not an ask round: asked passes through."""
    missing = payload.get("missing") or []
    page_lines, page, pages = _missing_page_lines(missing, requested, lang)
    notes = []
    if requested != page:
        notes.append(tr(lang, "imp.only_pages", pages=pages, page=page))
    elif page == (payload.get("page") or 1):
        notes.append(tr(lang, "imp.already_page", page=page, pages=pages))
    body = list(page_lines)
    pending_keys = [f["key"] for f in payload.get("fixes") or []] + \
        [f["key"] for f in payload.get("fills") or []]
    if pending_keys:
        body.append(tr(lang, "imp.still_actionable", keys=LIST_SEP[lang].join(pending_keys)))
    body.append(tr(lang, "imp.repark_guide"))
    walked = dict(payload)
    walked["page"] = page
    return {
        "intent": "parse_statement",
        "asked_count": asked,
        "preliminary_data": walked,
        "pending_interrupt_reason": "\n".join(notes + body),
        "interrupt_payload": {"options": _page_options(page, pages, lang)},
    }


def _report_and_park(db, uid, result, account_map, skipped_labels, created_labels,
                     mapped_provenance, ledgers, asked, category_map,
                     source_ledger_map, skipped_ledgers, created_ledgers,
                     chunk_ctx=None, chunk_key=None, chunk_view=None,
                     just_skipped=None, match=None, lang: str = "zh") -> dict:
    """Final step of the import walk once every mapping is settled (design
    §9): run reconciliation against the (chunk-filtered) statement — or
    reuse the walker's pre-computed `match` — render the report, and park
    the action-round interrupt. Returns None only in chunk mode with
    nothing actionable (walker marks the block skipped and continues);
    non-chunked no-action runs return a plain completion reply. Label-
    unmapped missing entries land in 未核对, never in 补记. The parked
    payload (stage "import_actions") carries parse_result plus the full
    mapping state so a mid-walk remap redo resumes without re-parsing the
    file or re-asking settled questions."""
    statement = chunk_view if chunk_view is not None else result.statement
    labels_of = lambda e: e.raw.get("account_label")
    acc_by_id = {a.id: a for a in db.query(Account).filter(Account.user_id == uid).all()}
    cat_by_id = {c.id: c for c in db.query(Category).filter(Category.user_id == uid).all()}
    mapped_ids = {aid for aid in account_map.values() if aid}

    if match is None:
        match = match_statement(
            db, uid, statement, mapped_ids,
            date_buffer_days=agent_settings.reconcile_date_buffer_days,
            post_date_buffer_days=agent_settings.reconcile_post_date_buffer_days,
            merchant_threshold=agent_settings.merchant_fuzzy_threshold,
            lang=lang,
        )

    # label-unmapped missing entries cannot be recorded — 未核对, not 补记
    unaccounted = []
    actionable_missing = []
    for e in match.missing:
        label = labels_of(e)
        if label in account_map:
            actionable_missing.append(e)
        elif label in skipped_labels:
            unaccounted.append((e, tr(lang, "imp.unaccounted_skipped",
                                      label=label or tr(lang, "imp.no_label"))))
        else:
            unaccounted.append((e, tr(lang, "imp.unaccounted_unmapped",
                                      label=label or tr(lang, "imp.no_label"))))

    ledgers_by_cur = {cur: db.get(Ledger, lid) for cur, lid in ledgers.items()}
    lg_by_id = {l.id: l for l in db.query(Ledger).filter(Ledger.owner_id == uid).all()}

    def _ledger_of(e):
        """Source-ledger mapping first; currency resolution is the fallback."""
        src = e.raw.get("ledger")
        lg = lg_by_id.get(source_ledger_map.get(src)) if src else None
        if lg is not None:
            return lg
        return ledgers_by_cur.get((e.currency or "").upper()) or \
            db.get(Ledger, ledgers.get(e.currency))

    source_name = tr(lang, "imp.source_wechat") if statement.doc_type == "wechat_bill" \
        else tr(lang, "imp.source_generic")
    head = tr(lang, "imp.report_title", source=source_name)
    if chunk_key is not None and chunk_ctx:
        head += tr(lang, "imp.report_chunk", key=chunk_key,
                   i=chunk_ctx.get("chunk_index", 0) + 1,
                   n=len(chunk_ctx.get("chunk_keys") or []),
                   count=len(statement.entries))
    elif statement.period_start and statement.period_end:
        head += tr(lang, "imp.report_period", start=statement.period_start,
                   end=statement.period_end, count=len(statement.entries))
    lines = [head]
    if just_skipped:
        lines.append(tr(lang, "imp.auto_skipped", n=len(just_skipped),
                        keys=LIST_SEP[lang].join(just_skipped)))
    if result.skipped_status:
        lines.append(tr(lang, "imp.refunds_ignored", n=result.skipped_status))
    if result.bad_rows:
        lines.append(tr(lang, "imp.bad_rows", n=result.bad_rows))
    if result.truncated:
        lines.append(tr(lang, "imp.truncated", n=agent_settings.import_max_rows))

    map_bits = []
    for label, aid in account_map.items():
        acc = acc_by_id.get(aid)
        if acc is not None:
            prov = mapped_provenance.get(label)
            if prov == "created":
                tag = tr(lang, "imp.tag_created", cur=acc.default_currency)
            else:
                tag = tr(lang, "imp.tag_mapped") if prov == "mapped" else tr(lang, "imp.tag_auto")
            map_bits.append(tr(lang, "imp.account_map_bit",
                               label=label or tr(lang, "imp.no_col_label"),
                               name=acc.name, tag=tag))
    if map_bits:
        lines.append(tr(lang, "imp.accounts_mapped_header",
                        bits=LIST_SEP[lang].join(map_bits)))
    if skipped_labels:
        lines.append(tr(lang, "imp.accounts_skipped_line",
                        labels=LIST_SEP[lang].join(l or tr(lang, "imp.no_col_label")
                                                  for l in skipped_labels)))
    lines.extend(_note_scope_lines(result, lang))
    if source_ledger_map:
        lg_bits = []
        for src, lid in source_ledger_map.items():
            lg = lg_by_id.get(lid)
            if lg is not None:
                tag = (tr(lang, "imp.tag_new") if src in created_ledgers else
                       tr(lang, "imp.tag_map") if src not in (lg.aliases or []) and src.lower() != lg.name.lower()
                       else "")
                lg_bits.append(tr(lang, "imp.ledger_map_bit", src=src, name=lg.name,
                                  cur=lg.currency,
                                  tag=f"（{tag}）" if tag else ""))
        if lg_bits:
            lines.append(tr(lang, "imp.ledger_map_header",
                            bits=LIST_SEP[lang].join(lg_bits)))
    if skipped_ledgers:
        lines.append(tr(lang, "imp.ledgers_skipped_line",
                        labels=LIST_SEP[lang].join(skipped_ledgers)))
    if category_map:
        same, mapped_bits = 0, []
        for src, cid in category_map.items():
            cat = cat_by_id.get(cid) if cid else None
            if cat is None:
                continue
            if src.strip().lower() == cat.name.lower():
                same += 1
            else:
                mapped_bits.append(tr(lang, "imp.cat_map_bit", src=src, name=cat.name))
        bit = tr(lang, "imp.cat_map_header", same=same)
        if mapped_bits:
            bit += LIST_SEP[lang] + LIST_SEP[lang].join(mapped_bits)
        lines.append(bit)

    # account-demotion un-do first: pairs whose entry label never mapped
    # must return to matched before the counts and the fixes list — else
    # they vanish from every visible bucket
    fixes, fills = [], []
    fix_candidates = []
    for m in list(match.mismatches):
        if m.kind == "account" and account_map.get(labels_of(m.entry)) is None:
            match.mismatches.remove(m)
            match.matched.append(MatchPair(m.entry, m.txn))
            continue
        fix_candidates.append(m)

    total = (len(match.matched) + len(actionable_missing) + len(match.mismatches)
             + len(match.uncertain) + len(unaccounted))
    lines.append(tr(lang, "rc.recorded_n", n=len(match.matched))
                 + (tr(lang, "rc.total_checked", n=total) if total else ""))

    # fixes/fills serialization — same shape the statement action round uses
    for m in fix_candidates:
        if m.kind == "account":
            target = acc_by_id.get(account_map.get(labels_of(m.entry)))
            m.detail = tr(lang, "imp.detail_account", account=m.txn.account_name,
                          target=target.name, tx_id=m.txn.id)
            m.fix = {"account_id": target.id}
    keys = _letter_keys(len(fix_candidates) + len(match.enrichment))
    for key, m in zip(keys, fix_candidates):
        fixes.append({"key": key, "kind": m.kind, "txn_id": m.txn.id,
                      "fix": dict(m.fix), "detail": m.detail})
    for key, c in zip(keys[len(fix_candidates):], match.enrichment):
        fills.append({"key": key, "txn_id": c.txn.id, "mode": c.mode, "merchant": c.merchant})

    if fixes:
        lines.append(tr(lang, "rc.fixes_header", n=len(fixes)))
        for f in fixes:
            verb = "删" if f["kind"] == "duplicate" else "改"
            lines.append(tr(lang, "rc.fix_line", key=f["key"], verb=verb, detail=f["detail"]))
    if fills:
        lines.append(tr(lang, "rc.fills_header", n=len(fills)) +
                     LIST_SEP[lang].join(f"{c['key']}(#{c['txn_id']})" for c in fills))

    payload_missing = []
    for e in actionable_missing:
        acc = acc_by_id.get(account_map.get(labels_of(e)) or -1)
        lg = _ledger_of(e)
        payload_missing.append({
            "type": e.type, "amount": str(e.amount), "currency": e.currency,
            "date": e.date.isoformat() if e.date else None,
            "txn_dt": e.raw.get("txn_dt"), "merchant": e.merchant,
            "title": e.raw.get("title"), "notes": e.notes or "",
            "ref": e.raw.get("ref"), "label": labels_of(e),
            "category": e.raw.get("category"),
            "category_target_name": (
                cat_by_id[category_map[e.raw.get("category")]].name
                if e.raw.get("category") in category_map
                and category_map[e.raw.get("category")] in cat_by_id else None),
            "source_ledger": e.raw.get("ledger"),
            "account_id": account_map.get(labels_of(e)),
            "account_name": acc.name if acc else None,
            "ledger_id": lg.id if lg else None,
            "ledger_currency": lg.currency if lg else None,
            "line": _entry_display_label(e, lang),
        })
    missing_pages = 1
    page = 1
    if payload_missing:
        page_lines, page, missing_pages = _missing_page_lines(payload_missing, lang=lang)
        lines.extend(page_lines)

    if statement.excluded:
        lines.append(tr(lang, "imp.neutral_header", n=len(statement.excluded)))
        for e in statement.excluded[:5]:
            lines.append(f"  · {e.date.strftime('%m-%d') if e.date else '?'} "
                         f"{e.raw.get('wechat_type') or e.merchant} {e.amount} {e.currency or ''}")
        if len(statement.excluded) > 5:
            lines.append(tr(lang, "imp.excluded_total", n=len(statement.excluded)))

    uncertain_all = list(match.uncertain) + unaccounted
    if uncertain_all:
        grouped: dict[str, int] = {}
        for _e, reason in uncertain_all:
            grouped[reason] = grouped.get(reason, 0) + 1
        lines.append(tr(lang, "imp.uncertain_header", n=len(uncertain_all),
                        groups=LIST_SEP[lang].join(
                            tr(lang, "imp.uncertain_group", reason=r, n=c)
                            for r, c in grouped.items())))
        for e, reason in uncertain_all[:UNCERTAIN_LIST_MAX]:
            acc = acc_by_id.get(account_map.get(labels_of(e)) or -1)
            when = e.date.strftime("%m-%d") if e.date else "?"
            lines.append(f"  · {when} {_entry_display_label(e, lang)} {e.amount} "
                         f"{e.currency or '?'}"
                         + (f" → {acc.name}" if acc else "") + f"（{reason}）")
        if len(uncertain_all) > UNCERTAIN_LIST_MAX:
            lines.append(tr(lang, "st.more_items",
                            n=len(uncertain_all) - UNCERTAIN_LIST_MAX))

    actionable = bool(payload_missing or fixes or fills)
    if not actionable:
        if chunk_ctx is not None:
            # a block whose items all fell into unaccounted/uncertain still
            # counts as walked — None lets _advance_chunks continue
            chunk_ctx["chunk_stats"].setdefault("skipped_blocks", []).append(chunk_key)
            return None
        lines.append(tr(lang, "imp.nothing_to_do", cleanup=tr(lang, "rc.cleanup_hint")))
        return {"reply": "\n".join(lines), "intent": "parse_statement"}

    if missing_pages > 1:
        lines.append(tr(lang, "imp.guide_paged"))
    else:
        lines.append(tr(lang, "imp.guide_single"))
    payload = {
        # distinct from the PDF round's "actions": parse_statement_node
        # dispatches on it BEFORE the extension routing, and the import
        # executor needs per-entry accounts/month grammar the PDF one lacks
        "stage": "import_actions", "source": statement.bank,
        "period": [statement.period_start.isoformat() if statement.period_start else None,
                   statement.period_end.isoformat() if statement.period_end else None],
        "account_map": dict(account_map),
        "category_map": dict(category_map),
        "category_proposals": [],   # consumed: don't rebuild on re-entry
        "ledgers": dict(ledgers),
        "missing": payload_missing, "fixes": fixes, "fills": fills,
        "page": page,
        # the redo path (mid-walk remap → flow re-run) resumes from this
        # payload — without parse_result and the mapping state a non-chunked
        # redo would re-parse the file and re-ask settled questions
        "parse_result": result,
        "skipped_labels": list(skipped_labels),
        "created_labels": list(created_labels),
        "mapped_provenance": dict(mapped_provenance),
        "source_ledger_map": dict(source_ledger_map),
        "skipped_ledgers": list(skipped_ledgers),
        "created_ledgers": list(created_ledgers),
    }
    if chunk_ctx:
        # chunk walk state rides along: parse_result for re-splitting on
        # nav resumes, index/stats for the walk itself
        for k, v in chunk_ctx.items():
            if k not in ("stage",):
                payload[k] = v
    return {
        "intent": "parse_statement",
        "asked_count": asked + 1,
        "preliminary_data": payload,
        "pending_interrupt_reason": "\n".join(lines),
        "interrupt_payload": {"options": _page_options(1, missing_pages, lang)},
    }


# ── action round (design §9.2-9.3) ─────────────────────────────────────

def _parse_month_actions(text: str, payload: dict) -> tuple[dict, list[str]]:
    """Import grammar adds month batching on top of the statement token set:
    the zh 「补YYYY-MM」 and its bare EN twin "YYYY-MM" (bare form is not a
    valid anything-else in an action round, so it's unambiguous)."""
    month_indices: set[int] = set()
    rest = []
    bare_ym = re.compile(r"^\d{4}-\d{2}$")
    for tok in re.split(r"[\s,，]+", (text or "").strip()):
        folded = fold_script(tok)
        m = _MONTH_ACTION_RE.match(folded)
        ym = None
        if m:
            ym = f"{m.group(1)}-{m.group(2)}"
        elif bare_ym.match(folded):
            ym = folded
        if ym is not None:
            hit = False
            for i, item in enumerate(payload.get("missing") or [], 1):
                if (item.get("date") or "").startswith(ym):
                    month_indices.add(i)
                    hit = True
            if not hit and m is None:
                # bare form naming no known month keeps today's error path
                rest.append(tok)
        else:
            rest.append(tok)
    parsed = _parse_actions(" ".join(rest), payload)
    parsed["missing"] |= month_indices
    return parsed


def _record_missing(db, item: dict, uid: int, category_map: dict | None = None,
                    rate: Decimal | None = None) -> Transaction:
    """One confirmed import entry — per-item account/ledger (design §9.3),
    source time-of-day preserved as naive UTC (frontend renders wall
    clock), category via the confirmed mapping
    (design §6; unmapped sources stay NULL/未分类, and their name rides in
    the title as the last resort — the report label's fallback for
    分类-only rows — or in notes when the title is taken).
    A pre-fetched
    timeseries rate overrides _compute_base for cross-currency entries."""
    amt = Decimal(str(item["amount"]))
    cur = (item.get("currency") or item.get("ledger_currency") or "CNY").upper()
    lg_cur = item.get("ledger_currency") or cur
    raw_dt = item.get("txn_dt")
    txn_dt = to_storage_utc(
        datetime.fromisoformat(raw_dt) if isinstance(raw_dt, str) else None,
        agent_settings.user_timezone)
    on_date = txn_dt.date().isoformat() if txn_dt and txn_dt.date() < datetime.utcnow().date() else None
    if rate is not None:
        base = amt * rate
    else:
        rate, base = _compute_base(amt, cur, lg_cur, None, on_date)
    notes = "导入对账补记"
    if item.get("notes"):
        notes += f"；{item['notes']}"
    # provenance the mapping erased: a non-passthrough mapping, an unmapped
    # category displaced from the title, and the source app's own ledger
    # name belong in notes for audit/回溯
    source_cat = item.get("category")
    target_name = item.get("category_target_name")
    mapped_cat = (category_map or {}).get(source_cat)
    # 不映射 source category: the report label falls back to it (a 分类-only
    # row carries its only semantics there), so the record must carry it too
    unmapped_cat = source_cat.strip() if source_cat and mapped_cat is None else None
    if source_cat and target_name and source_cat.strip() != target_name.strip():
        notes += f"；原分类: {source_cat.strip()}"
    elif unmapped_cat and (item.get("title") or item.get("merchant")
                           or item.get("notes")):
        notes += f"；原分类: {unmapped_cat}"
    if item.get("source_ledger"):
        notes += f"；原账本: {item['source_ledger']}"
    ref = item.get("ref")
    if ref and len(ref) >= 8:
        notes += f"；单号尾{ref[-8:]}"
    tx = Transaction(
        type=item["type"], ledger_id=item.get("ledger_id"), category_id=mapped_cat,
        user_id=uid, account_id=item.get("account_id"),
        original_amount=amt, currency=cur,
        exchange_rate=rate, base_amount=base, base_currency=lg_cur,
        title=(item.get("title") or item.get("merchant") or item.get("notes")
               or unmapped_cat or "导入补记")[:120],
        merchant=(item.get("merchant") or "")[:120] or None,
        notes=notes, txn_date=normalize_txn_date(txn_dt),
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    return tx


async def _remap_account_label(state: dict, payload: dict, label: str, target: str) -> dict:
    """Apply one mid-walk account remap (label is the file's canonical
    label): resolve the target, MOVE the alias off any other claimer (a
    seeded bilingual alias is usually what mis-mapped it), then re-run the
    flow so the current block re-reconciles under the new mapping."""
    account_map = payload.get("account_map") or {}
    uid = state.get("user_id")
    asked = state.get("asked_count", 0)
    lang = lang_of(state)
    db = _get_session()
    try:
        acc = _resolve_account(db, target, uid)[0]
        if acc is None:
            return {
                "intent": "parse_statement", "asked_count": asked + 1,
                "preliminary_data": payload,
                "pending_interrupt_reason": tr(lang, "imp.remap_not_yours", target=target),
            }
        for other in db.query(Account).filter(Account.user_id == uid).all():
            if other.id == acc.id or not other.aliases:
                continue
            kept = [str(a) for a in other.aliases
                    if str(a).strip().lower() != label.lower()]
            if len(kept) != len(other.aliases):
                other.aliases = kept
        db.commit()   # the moves must persist even when _persist_alias no-ops
        _persist_alias(db, acc, label)
        account_map[label] = acc.id
        payload["skipped_labels"] = [s for s in (payload.get("skipped_labels") or [])
                                     if (s or "").lower() != label.lower()]
        provenance = dict(payload.get("mapped_provenance") or {})
        provenance[label] = "mapped"
        payload["mapped_provenance"] = provenance
    finally:
        db.close()

    carry = dict(payload)
    carry["stage"] = None
    redo = await import_ledger_node(
        {**state, "text": "", "hitl_data": carry, "preliminary_data": None})
    head = tr(lang, "imp.remap_done", label=label, name=acc.name)
    if redo.get("pending_interrupt_reason"):
        redo["pending_interrupt_reason"] = head + redo["pending_interrupt_reason"]
    elif redo.get("reply"):
        redo["reply"] = head + redo["reply"]
    return redo


async def _try_account_correction(state: dict, payload: dict) -> dict | None:
    """Regex fast path for mid-walk remaps (「wechat 对应的是 WechatHK」) —
    only fires when the left side names a label this import already
    mapped/skipped and a separator is present; anything else falls through
    to the normal action parser (the L2 op layer catches the remaining
    phrasings with a `remap` op)."""
    m = _ACCOUNT_CORRECT_RE.match((state.get("text") or "").strip())
    if m is None:
        return None
    label = m.group(1).strip()
    target = m.group(2).strip().rstrip("。，！!？?")
    all_labels = list((payload.get("account_map") or {})) + list(payload.get("skipped_labels") or [])
    if label.lower() not in {str(l).lower() for l in all_labels if l}:
        return None                       # not about a label of this import
    # the user's casing must never fork a second key — write under the
    # file's canonical label or the old mapping survives the redo
    label = next(str(l) for l in all_labels if l and str(l).lower() == label.lower())
    return await _remap_account_label(state, payload, label, target)


async def _execute_actions(state: dict, payload: dict) -> dict:
    uid = state.get("user_id")
    asked = state.get("asked_count", 0)
    lang = lang_of(state)
    text = (state.get("text") or "").strip()
    requested = _page_nav_request(text, payload)
    if requested is not None:
        return _repark_page(payload, requested, asked, lang)
    correction = await _try_account_correction(state, payload)
    if correction is not None:
        return correction
    missing = payload.get("missing") or []
    # 本页全补 expands to the current page's global index range — composes
    # with the rest of the action grammar（「本页全补 改A」）
    if missing and re.search(r"(?:^|\s)本页全补(?=\s|$)", text):
        size = max(1, agent_settings.import_page_size)
        page = payload.get("page") or 1
        lo, hi = (page - 1) * size + 1, min(page * size, len(missing))
        text = re.sub(r"(?:^|\s)本页全补(?=\s|$)", f" {lo}-{hi} ", text).strip()
    fixes = {f["key"]: f for f in payload.get("fixes") or []}
    fills = {f["key"]: f for f in payload.get("fills") or []}
    parsed = _parse_month_actions(text, payload)
    if not any((parsed["missing"], parsed["fixes"], parsed["fills"])) and not parsed["ignore"]:
        # L2 op fallback for free-text replies（「把1到3笔都记上」「wechat 弄成 WechatHK」）
        ops = await _normalize_action_ops(state.get("text") or "", payload)
        remap = next((o for o in ops if o["op"] == "remap"), None)
        if remap is not None:
            return await _remap_account_label(state, payload,
                                              remap["label"], remap["value"])
        if ops:
            parsed = _action_ops_to_parsed(ops)

    lines: list[str] = []
    errors: list[str] = list(parsed["bad"])
    done_missing: set[int] = set()
    done_fixes: set[str] = set()
    done_fills: set[str] = set()

    mixed = _mixed_ignore_interrupt(parsed, asked, payload, lang)
    if mixed:
        return mixed
    if parsed["ignore"]:
        if payload.get("chunk_keys"):
            walked = dict(payload)
            walked["chunk_index"] = payload.get("chunk_index", 0) + 1
            return _chunk_nav_interrupt(walked, asked, lang)
        return {"reply": tr(lang, "imp.ignored_done",
                           cleanup=tr(lang, "rc.cleanup_hint")),
                "intent": "parse_statement"}

    if not any((parsed["missing"], parsed["fixes"], parsed["fills"])):
        return _action_round_interrupt(
            tr(lang, "imp.actions_unguided"),
            asked, payload,
            _page_options(payload.get("page") or 1, _missing_pages(missing), lang))

    for key, verb in parsed["fixes"].items():
        if key not in fixes:
            errors.append(tr(lang, "rc.no_such_item", key=key))
            continue
        if not verb:
            verb = "删" if fixes[key]["kind"] == "duplicate" else "改"
            parsed["fixes"][key] = verb
        if verb == "删" and fixes[key]["kind"] != "duplicate":
            errors.append(tr(lang, "rc.err_delete_dup_only", key=key))
        elif verb == "改" and fixes[key]["kind"] == "duplicate":
            errors.append(tr(lang, "rc.err_dup_needs_delete", key=key))
    _validate_fill_keys(parsed, fills, errors, lang)

    if parsed["missing"]:
        # batched FX (design §9.4): one frankfurter timeseries per
        # (currency, ledger-currency, month) — per-entry lookups would
        # hammer the API across a 2-year import
        series_cache: dict[tuple, dict | None] = {}
        for idx in sorted(parsed["missing"]):
            item = missing[idx - 1]
            cur, lg = (item.get("currency") or "").upper(), (item.get("ledger_currency") or "").upper()
            if cur != lg and item.get("date"):
                ym = item["date"][:7]
                key = (cur, lg, ym)
                if key not in series_cache:
                    month_end = (date.fromisoformat(f"{ym}-01")
                                 + timedelta(days=31)).replace(day=1) - timedelta(days=1)
                    series_cache[key] = get_rate_series(cur, lg, f"{ym}-01", month_end.isoformat())

        def _rate_for(item) -> Decimal | None:
            cur, lg = (item.get("currency") or "").upper(), (item.get("ledger_currency") or "").upper()
            if cur == lg:
                return None
            series = series_cache.get((cur, lg, (item.get("date") or "")[:7]))
            if not series:
                return None
            days = sorted(d for d in series if d <= (item.get("date") or "9999"))
            if not days:
                return None
            return Decimal(str(series[days[-1]]))

        db = _get_session()
        try:
            recorded = []
            for idx in sorted(parsed["missing"]):
                item = missing[idx - 1]
                if not item.get("account_id") or not item.get("ledger_id"):
                    errors.append(tr(lang, "imp.err_no_account", idx=idx))
                    continue
                rate = _rate_for(item)
                cross = (item.get("currency") or "").upper() != (item.get("ledger_currency") or "").upper()
                if cross and rate is None:
                    errors.append(tr(lang, "imp.err_no_rate", idx=idx))
                    continue
                tx = _record_missing(db, item, uid, payload.get("category_map"), rate)
                label = (item.get("merchant") or item.get("title")
                         or item.get("category") or "")
                recorded.append(f"#{tx.id} {label}")
                done_missing.add(idx)
            if recorded:
                cat_map = payload.get("category_map") or {}
                mapped_n = sum(1 for idx in parsed["missing"]
                               if idx in done_missing
                               and cat_map.get(missing[idx - 1].get("category")))
                if mapped_n == len(recorded):
                    cat_note = tr(lang, "imp.cat_note_mapped")
                elif mapped_n == 0:
                    cat_note = tr(lang, "imp.cat_note_none")
                else:
                    cat_note = tr(lang, "imp.cat_note_mixed", mapped=mapped_n,
                                  unmapped=len(recorded) - mapped_n)
                lines.append(tr(lang, "imp.recorded_missing", n=len(recorded),
                                note=cat_note, list=LIST_SEP[lang].join(recorded)))
        except Exception as e:
            db.rollback()
            errors.append(tr(lang, "rc.batch_failed", error=e))
        finally:
            db.close()

    _run_fix_actions(parsed, fixes, uid, lines, errors, done_fixes, lang=lang)
    _run_fill_actions(parsed, fills, uid, lines, errors, done_fills, lang)

    if errors:
        err_sep = SEP[lang]
        lines.append(tr(lang, "rc.errors_prefix") + err_sep.join(errors))

    remaining_missing, remaining_fixes, remaining_fills = _remaining_items(
        payload, done_missing, done_fixes, done_fills)
    remaining = bool(remaining_missing or remaining_fixes or remaining_fills)

    reply = "\n".join(lines)
    if not remaining:
        if payload.get("chunk_keys"):
            walked = dict(payload)
            stats = dict(payload.get("chunk_stats") or {})
            stats["recorded"] = stats.get("recorded", 0) + len(done_missing)
            stats["fixed"] = stats.get("fixed", 0) + len(done_fixes)
            stats["filled"] = stats.get("filled", 0) + len(done_fills)
            walked["chunk_stats"] = stats
            walked["chunk_index"] = payload.get("chunk_index", 0) + 1
            nav = _chunk_nav_interrupt(walked, asked, lang)
            if "reply" in nav:
                nav["reply"] = reply + "\n" + nav["reply"]
            else:
                nav["pending_interrupt_reason"] = reply + "\n" + nav["pending_interrupt_reason"]
            return nav
        return {"reply": reply + tr(lang, "imp.round_done",
                                    cleanup=tr(lang, "rc.cleanup_hint")),
                "intent": "parse_statement"}

    parts = _remaining_parts(remaining_missing, remaining_fixes, remaining_fills,
                             lang=lang)
    walked = dict(payload)
    stats_now = dict(payload.get("chunk_stats") or {})
    stats_now["recorded"] = stats_now.get("recorded", 0) + len(done_missing)
    stats_now["fixed"] = stats_now.get("fixed", 0) + len(done_fixes)
    stats_now["filled"] = stats_now.get("filled", 0) + len(done_fills)
    walked["chunk_stats"] = stats_now
    repark = {
        "stage": "import_actions", "source": payload.get("source"),
        "period": payload.get("period"),
        "account_map": payload.get("account_map"),
        "category_map": payload.get("category_map"),
        "ledgers": payload.get("ledgers"),
        "missing": remaining_missing, "fixes": remaining_fixes, "fills": remaining_fills,
    }
    for k in ("parse_result", "skipped_labels", "created_labels",
              "mapped_provenance", "source_ledger_map", "skipped_ledgers",
              "created_ledgers", "source_note", "chunk_keys", "chunk_index",
              "chunk_granularity", "chunk_months"):
        if payload.get(k) is not None:
            repark[k] = payload[k]
    repark["chunk_stats"] = stats_now
    page, pages = 1, 1
    if remaining_missing:
        page_lines, page, pages = _missing_page_lines(remaining_missing, payload.get("page") or 1, lang)
        repark["page"] = page
        part_sep = SEP[lang]
        tail_sep = ":" if lang == "en" else "："
        reply += "\n" + tr(lang, "rc.remain_prefix") + part_sep.join(parts) + tail_sep + "\n" + "\n".join(page_lines)
        reply += "\n" + tr(lang, "rc.remain_continue_short")
    else:
        part_sep = SEP[lang]
        reply += "\n" + tr(lang, "rc.remain_prefix") + part_sep.join(parts) + tr(lang, "rc.remain_continue")
    return _action_round_interrupt(reply, asked, repark, _page_options(page, pages, lang))


# ── category mapping (design §6) ───────────────────────────────────────

def _persist_category_alias(db, uid: int, source_name: str, target) -> bool:
    """Store a confirmed mapping as the target category's alias. Refused
    when another category already claims the name — an alias claimed twice
    would poison resolution; the mapping still works this run, it just
    doesn't persist (never silently re-bound)."""
    source_name = (source_name or "").strip()
    for other in db.query(Category).filter(Category.user_id == uid).all():
        if other.id == target.id:
            continue
        if other.name.lower() == source_name.lower() or any(
                source_name.lower() == str(x).lower() for x in (other.aliases or [])):
            return False
    existing = [str(x) for x in (target.aliases or [])]
    if source_name.lower() not in (x.lower() for x in existing):
        target.aliases = existing + [source_name]
        db.commit()
    return True


async def _build_category_proposals(statement, categories, llm_fn, settled=None):
    """Exact CI name passthrough (type-agreeing) maps directly — no LLM,
    no ask. The rest get ONE LLM proposal each, validated against the
    user's real same-type categories; invalid targets read as None.
    Sources already in `settled` (a prior round's answers, including
    explicit 跳过 → None) are final — skipped, never re-proposed.
    Returns (direct_map, proposals)."""
    src: dict[str, dict] = {}
    for e in statement.entries:
        name = e.raw.get("category")
        if not name:
            continue
        info = src.setdefault(name, {"count": 0, "expense": 0, "income": 0})
        info["count"] += 1
        info[e.type if e.type in ("expense", "income") else "expense"] += 1

    by_name = {c.name.lower(): c for c in categories}
    by_alias: dict[str, Category] = {}
    for c in categories:
        for alias in (c.aliases or []):
            # first claimant wins; a double-claimed alias never persists
            # (see _persist_category_alias), so collisions here are legacy data
            by_alias.setdefault(str(alias).strip().lower(), c)
    direct: dict[str, int] = {}
    nonexact: list[tuple[str, int, str]] = []
    for name, info in src.items():
        if name in (settled or {}):
            continue
        hit = by_name.get(name.strip().lower()) or by_alias.get(name.strip().lower())
        direction = "expense" if info["expense"] >= info["income"] else "income"
        # type must agree: an expense source never maps onto an income category
        if hit is not None and hit.type.value == direction:
            direct[name] = hit.id
        else:
            nonexact.append((name, info["count"], direction))
    if not nonexact:
        return direct, []

    from app.agent.graphs.prompts import CATEGORY_MAP_PROMPT
    targets = "\n".join(f"- {c.name}:{c.type.value}" for c in categories)
    sources = "\n".join(f"- {n}:{c}笔:{d}" for n, c, d in nonexact)
    suggestion: dict[str, str | None] = {}
    try:
        resp = await llm_fn(temperature=0.0).ainvoke([
            {"role": "system", "content": CATEGORY_MAP_PROMPT.format(
                target_categories=targets, source_categories=sources)},
        ])
        suggestion = _safe_json(resp.content or "") if resp.content else {}
        if not isinstance(suggestion, dict):
            suggestion = {}
    except Exception as exc:
        logger.warning("category_map_llm_failed", error=str(exc))
        suggestion = {}

    valid_by_dir = {
        d: {c.name.lower(): c.name for c in categories if c.type.value == d}
        for d in ("expense", "income")
    }
    proposals = []
    for name, count, direction in nonexact:
        raw_target = suggestion.get(name)
        target = valid_by_dir[direction].get(str(raw_target or "").strip().lower())
        proposals.append({"source": name, "count": count,
                          "suggestion": target})   # None = 建议不映射
    return direct, proposals


def _ask_categories_interrupt(proposals, asked: int, carry: dict,
                              lang: str = "zh") -> dict:
    lines = [tr(lang, "imp.cat_ask_header")]
    for i, p in enumerate(proposals, 1):
        suggestion = p.get("suggestion") or tr(lang, "imp.cat_no_map")
        lines.append(tr(lang, "imp.cat_ask_line", i=i, source=p["source"],
                        suggestion=suggestion, count=p["count"]))
    lines.append(tr(lang, "imp.cat_ask_guide"))
    carry["stage"] = "category_map"
    carry["category_proposals"] = proposals
    return {
        "intent": "parse_statement",
        "asked_count": asked + 1,
        "preliminary_data": carry,
        "pending_interrupt_reason": "\n".join(lines),
        "interrupt_payload": {"options": [
            {"label": tr(lang, "rc.opt_confirm"), "value": "确认"},
            {"label": tr(lang, "rc.opt_map_none"), "value": "都不映射"},
        ]},
    }


async def _apply_category_answers(db, uid: int, text: str, proposals,
                                  category_map, lang: str = "zh") -> list[str]:
    errors: list[str] = []
    text = (text or "").strip()
    categories = db.query(Category).filter(Category.user_id == uid).all()

    def _target_for(name: str):
        return next((c for c in categories if c.name.lower() == name.strip().lower()), None)

    def _confirm(source: str, suggestion: str | None):
        if suggestion:
            target = _target_for(suggestion)
            if target is not None:
                category_map[source] = target.id
                _persist_category_alias(db, uid, source, target)
                return
        category_map[source] = None   # unmapped → NULL on records

    if text in ("确认", "都确认", "确认全部", "按建议", "ok", "好",
                "confirm", "yes", "y"):
        for p in proposals:
            _confirm(p["source"], p.get("suggestion"))
        return []
    if fold_script((text or "").strip()).lower() in _ALL_SKIP_WORDS:
        for p in proposals:
            category_map[p["source"]] = None
        return []

    answers, bad, llm_used = await _parse_answers(
        text, [p["source"] for p in proposals], "category")
    if not answers:
        return [tr(lang, "imp.cat_err_format")]
    for i, p in enumerate(proposals, 1):
        ans = answers.get(i)
        if ans is None:
            continue
        if ans in ("跳过", "不映射", "忽略", "skip", "ignore", "none"):
            category_map[p["source"]] = None
            continue
        target = _target_for(ans)
        if target is None:
            errors.append(tr(lang, "imp.err_not_your_category", ans=ans))
            continue
        _confirm(p["source"], target.name)
    if bad and not llm_used:
        errors.append(tr(lang, "imp.err_unparsed_prefix",
                         tokens=LIST_SEP[lang].join(bad)))
    return errors


# ── source-ledger mapping (user-confirmed): the source app's own ledger
# column is a STRONGER signal than entry currency — 团团's travel ledgers
# (202512 关东…) would all collapse into the one JPY ledger otherwise ──

def _resolve_one_ledger(label: str, ledgers: list):
    hit = next((l for l in ledgers if l.name.lower() == label.strip().lower()), None)
    if hit is None:
        hit = next((l for l in ledgers if any(
            label.strip().lower() == str(a).strip().lower()
            for a in (l.aliases or []))), None)
    return hit


def _persist_ledger_alias(db, uid: int, source_name: str, target) -> bool:
    """Same refusal rule as categories: a name claimed by another ledger
    never silently re-binds."""
    source_name = (source_name or "").strip()
    for other in db.query(Ledger).filter(Ledger.owner_id == uid).all():
        if other.id != target.id and (
                other.name.lower() == source_name.lower() or any(
                    source_name.lower() == str(a).strip().lower()
                    for a in (other.aliases or []))):
            return False
    existing = [str(a) for a in (target.aliases or [])]
    if source_name.lower() not in (a.lower() for a in existing):
        target.aliases = existing + [source_name]
        db.commit()
    return True


def _source_ledgers_with_counts(statement) -> dict[str, int]:
    counts: dict[str, int] = {}
    for e in statement.entries:
        src = e.raw.get("ledger")
        if src:
            counts[src] = counts.get(src, 0) + 1
    return counts


def _ledger_currency_of_source(statement, source: str) -> str:
    """Dominant entry currency under one source ledger — the currency a
    新建 ledger gets."""
    counts: dict[str, int] = {}
    for e in statement.entries:
        if e.raw.get("ledger") == source and e.currency:
            counts[e.currency] = counts.get(e.currency, 0) + 1
    return max(counts, key=counts.get) if counts else "CNY"


def _ask_ledgers_interrupt(unresolved, ledgers, asked: int, carry: dict,
                           lang: str = "zh") -> dict:
    lines = [tr(lang, "imp.ask_ledgers_header", n=len(unresolved))]
    options: list[dict] = []
    for i, (src, count) in enumerate(unresolved, 1):
        lines.append(tr(lang, "imp.ask_ledger_line", i=i, src=src, count=count))
        if len(options) < 3:
            options.append({"label": tr(lang, "imp.opt_new_i", i=i),
                            "value": f"{i}=新建"})
    for l in ledgers[:6 - len(options)]:
        options.append({"label": l.name, "value": l.name})
    lines.append(tr(lang, "imp.ask_ledgers_guide"))
    carry["stage"] = "ledger_map"
    carry["ledger_unresolved"] = unresolved
    return {
        "intent": "parse_statement",
        "asked_count": asked + 1,
        "preliminary_data": carry,
        "pending_interrupt_reason": "\n".join(lines),
        "interrupt_payload": {"options": options},
    }


async def _apply_ledger_answers(db, uid: int, text: str, unresolved, statement,
                          ledger_map: dict, skipped: list, created: list,
                          lang: str = "zh") -> list[str]:
    errors: list[str] = []
    if fold_script((text or "").strip()).lower() in _ALL_SKIP_WORDS:
        skipped.extend(src for src, _c in unresolved)
        return []
    ledgers = db.query(Ledger).filter(Ledger.owner_id == uid).all()
    answers, bare, llm_used = await _parse_answers(
        text, [src for src, _c in unresolved], "ledger", bare_degrade=True)

    for i, (src, _count) in enumerate(unresolved, 1):
        ans = answers.get(i)
        if ans is None:
            continue
        if ans in ("跳过", "忽略", "skip", "ignore"):
            skipped.append(src)
            continue
        if ans.startswith("新建") or ans.lower() == "new":
            currency = _ledger_currency_of_source(statement, src)
            lg = Ledger(owner_id=uid, name=src, currency=currency, aliases=[src])
            db.add(lg)
            db.commit()
            db.refresh(lg)
            ledger_map[src] = lg.id
            created.append(src)
            continue
        target = _resolve_one_ledger(ans, ledgers)
        if target is None:
            errors.append(tr(lang, "imp.err_not_your_ledger", ans=ans))
            continue
        ledger_map[src] = target.id
        _persist_ledger_alias(db, uid, src, target)
    if not answers:
        errors.append(tr(lang, "imp.err_answer_format"))
    elif bare and not llm_used:
        errors.append(tr(lang, "imp.err_unparsed_prefix",
                         tokens=LIST_SEP[lang].join(bare)))
    return errors


# ── chunked walk (design §7) ───────────────────────────────────────────

def _ask_chunk_granularity(span, asked: int, carry: dict, error: str | None = None,
                          lang: str = "zh") -> dict | None:
    if asked >= 3:
        return None   # caller falls through to month granularity
    lines = [tr(lang, "imp.chunk_ask_head", start=span[0], end=span[1]),
             tr(lang, "imp.chunk_ask_guide")]
    if error:
        lines.append(f"❌ {error}")
    carry["stage"] = "chunk_size"
    return {
        "intent": "parse_statement",
        "asked_count": asked + 1,
        "preliminary_data": carry,
        "pending_interrupt_reason": "\n".join(lines),
        "interrupt_payload": {"options": [
            {"label": tr(lang, "imp.opt_month"), "value": "按月"},
            {"label": tr(lang, "imp.opt_quarter"), "value": "按季度"},
        ]},
    }


def _filter_statement_months(statement: NormalizedStatement, months: list[str]) -> NormalizedStatement:
    keep = set(months)
    entries = [e for e in statement.entries if e.date and e.date.strftime("%Y-%m") in keep]
    excluded = [e for e in statement.excluded if e.date and e.date.strftime("%Y-%m") in keep]
    dated = [e.date for e in entries + excluded if e.date]
    statement.entries = entries
    statement.excluded = excluded
    if dated:
        statement.period_start, statement.period_end = min(dated), max(dated)
    return statement


def _chunk_view(statement: NormalizedStatement, chunk: ImportChunk) -> NormalizedStatement:
    """Per-block statement for matching — period pinned to the block so the
    txn pool window follows it."""
    view = NormalizedStatement(
        doc_type=statement.doc_type, is_credit_card=False, bank=statement.bank,
        card_last4="", period_start=chunk.start, period_end=chunk.end,
        period_derived=True, truncated_entries=statement.truncated_entries,
    )
    view.entries = [e for e in statement.entries if e.date and chunk.start <= e.date <= chunk.end]
    view.excluded = [e for e in statement.excluded if e.date and chunk.start <= e.date <= chunk.end]
    return view


def _chunk_finish_reply(stats: dict, total_blocks: int, lang: str = "zh") -> dict:
    skipped = stats.get("skipped_blocks") or []
    skipped_note = (tr(lang, "imp.chunk_done_skipped_note", n=len(skipped))
                    if skipped else "")
    lines = [tr(lang, "imp.chunk_done",
                recorded=stats.get("recorded", 0), fixed=stats.get("fixed", 0),
                filled=stats.get("filled", 0), skipped=skipped_note)]
    lines.append(tr(lang, "rc.cleanup_hint"))
    return {"reply": "\n".join(lines), "intent": "parse_statement"}


def _chunk_nav_interrupt(payload: dict, asked: int, lang: str = "zh") -> dict:
    keys = payload.get("chunk_keys") or []
    idx = payload.get("chunk_index", 0)
    stats = payload.get("chunk_stats") or {}
    nxt = keys[idx] if idx < len(keys) else None
    if nxt is None:
        return _chunk_finish_reply(stats, len(keys), lang)
    carry = dict(payload)
    carry["stage"] = "chunk_nav"
    return {
        "intent": "parse_statement",
        "asked_count": asked + 1,
        "preliminary_data": carry,
        "pending_interrupt_reason": (
            tr(lang, "imp.chunk_nav_done",
               recorded=stats.get("recorded", 0), fixed=stats.get("fixed", 0))
            + "\n" + tr(lang, "imp.chunk_nav_next", key=nxt)),
        "interrupt_payload": {"options": [
            {"label": tr(lang, "rc.opt_continue"), "value": "继续"},
            {"label": tr(lang, "rc.opt_stop"), "value": "停"},
        ]},
    }


def _block_covers(block_key: str, months: list[str]) -> bool:
    """Month expressions must land on the block COVERING them — a quarter
    block (2026-Q3) owns July just as a month block (2026-07) does."""
    year = int(block_key[:4])
    if "Q" in block_key:
        q = int(block_key.split("Q")[1])
        span = range(3 * q - 2, 3 * q + 1)
        return any(int(m[5:7]) in span and int(m[:4]) == year for m in months)
    return block_key in months


def _block_carry_for(carry, keys, idx, stats) -> dict:
    block_carry = dict(carry)
    block_carry.update({
        "chunk_keys": keys, "chunk_index": idx, "chunk_stats": stats,
    })
    return block_carry


def _advance_chunks(db, uid, result, carry, nav_text, asked, lang: str = "zh",
                    chunk_map=None):
    """Walk blocks from carry["chunk_index"]: actionless blocks auto-skip
    (merged into one line), the first actionable block parks its report."""
    statement = result.statement
    keys: list[str] = carry.get("chunk_keys") or []
    idx: int = carry.get("chunk_index", 0)
    stats: dict = carry.get("chunk_stats") or {
        "recorded": 0, "fixed": 0, "filled": 0, "skipped_blocks": []}
    if chunk_map is None:
        gran = carry.get("chunk_granularity") or "month"
        chunk_map = {c.key: c for c in split_chunks(
            statement.entries, statement.excluded, gran)}

    if nav_text is not None:
        text = nav_text.strip()
        months, err = None, None
        if statement.period_start and statement.period_end:
            months, err = parse_month_range(
                text, (statement.period_start, statement.period_end), lang)
        if err:
            bad = _chunk_nav_interrupt({**carry, "chunk_index": idx}, asked, lang)
            bad["pending_interrupt_reason"] += f"\n❌ {err}"
            return bad
        if months:
            target = next((k for k in keys if _block_covers(k, months)), None)
            if target is None:
                bad = _chunk_nav_interrupt({**carry, "chunk_index": idx}, asked, lang)
                bad["pending_interrupt_reason"] += "\n❌ " + tr(lang, "imp.err_month_not_in_blocks")
                return bad
            idx = keys.index(target)
        elif fold_script(text.strip()).lower() in _CHUNK_STOP_WORDS:
            return _chunk_finish_reply(stats, len(keys), lang)
        # 继续/下一块/next/anything else → fall through to current idx

    newly_skipped: list[str] = []
    while idx < len(keys):
        key = keys[idx]
        chunk = chunk_map.get(key)
        if chunk is None:
            idx += 1
            continue
        view = _chunk_view(statement, chunk)
        mapped_ids = {aid for aid in (carry.get("account_map") or {}).values() if aid}
        match = match_statement(
            db, uid, view, mapped_ids,
            date_buffer_days=agent_settings.reconcile_date_buffer_days,
            post_date_buffer_days=agent_settings.reconcile_post_date_buffer_days,
            merchant_threshold=agent_settings.merchant_fuzzy_threshold,
            lang=lang,
        )
        account_map = carry.get("account_map") or {}
        skipped_labels = carry.get("skipped_labels") or []
        landed = _report_and_park(
            db, uid, result, account_map, skipped_labels,
            carry.get("created_labels") or [], carry.get("mapped_provenance") or {},
            carry.get("ledgers") or {}, asked, carry.get("category_map") or {},
            carry.get("source_ledger_map") or {}, carry.get("skipped_ledgers") or [],
            carry.get("created_ledgers") or [],
            chunk_ctx=_block_carry_for(carry, keys, idx, stats),
            chunk_key=key, chunk_view=view, just_skipped=newly_skipped, match=match,
            lang=lang)
        if landed is None:
            newly_skipped.append(key)
            idx += 1
            continue
        return landed
    return _chunk_finish_reply(stats, len(keys), lang)
