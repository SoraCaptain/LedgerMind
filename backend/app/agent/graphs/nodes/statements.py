"""Statement (monthly PDF) reconcile node — extract → normalize → match → report.

Stage machine over the pending mechanism (step 5a): first run extracts and
either asks for the PDF password / statement account (HITL interrupts) or
produces the reconcile report and parks an "actions" payload for the reply
round. Step 5b parses the user's action reply (补记/改/删/填) from that
payload — every data change stays confirm-gated.
"""

import json
import os
import re

import httpx
from datetime import datetime, time, timedelta
from decimal import Decimal

import structlog

from app.agent.config import settings as agent_settings
from app.agent.graphs.prompts import STATEMENT_EXTRACTION_PROMPT
from app.agent.graphs.resolvers import _resolve_account
from app.agent.graphs.utils import _safe_json, merge_resume_fields
from app.agent.graphs.nodes.ledger_import import (
    TABULAR_IMPORT_EXTS,
    _action_ops_to_parsed,
    _normalize_action_ops,
    _normalize_answers_llm,
    import_ledger_node,
)
from app.agent.tools.transactions_tools import (
    RateFetchError,
    _compute_base,
    _get_session,
    delete_transaction,
    update_transaction,
)
from app.agent.tools.vision_tools import _ocr_via_vllm
from app.models.account import Account
from app.models.chat_message import ChatMessage
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.routers.upload import UPLOAD_DIR
from app.schemas.transaction import normalize_txn_date, to_storage_utc
from app.services.pdf_extract import extract_pdf_text
from app.services.reconciliation import (
    MatchResult,
    NormalizedStatement,
    _days_apart,
    entry_label,
    match_statement,
    normalize_statement_entries,
    strip_post_date_note,
)

logger = structlog.get_logger()

# long statements: cap the transcription fed to the extraction LLM
_MAX_LLM_CHARS = 12000

_LABELS_CN = {
    "boundary": "边界过账，可能属上/本期",
    "next_statement": "可能延至下期入账",
    "unmatched": "记错账户/日期的候选线索",
}


async def _llm_extract_raw(prompt_text: str) -> str:
    """Statement extraction through the configured extraction endpoint.

    Uses the OCR_* trio (hosted DeepSeek in cloud .env, local vLLM on the
    Jetson). Hosted reasoning models burn the whole token budget on thinking
    before emitting JSON (observed: finish=length with 0 content chars), so
    thinking is disabled — and local vLLM may reject the unknown param,
    hence the 400 retry without it.
    """
    url = (agent_settings.ocr_api_url or agent_settings.llm_api_url).rstrip("/") + "/chat/completions"
    key = agent_settings.ocr_api_key or agent_settings.llm_api_key or "dummy"
    payload = {
        "model": agent_settings.ocr_model or agent_settings.model_name,
        "messages": [{"role": "user", "content": prompt_text}],
        "max_tokens": 8192,
        "temperature": 0,
        "thinking": {"type": "disabled"},
    }
    async with httpx.AsyncClient(timeout=agent_settings.ocr_timeout) as client:
        resp = await client.post(url, json=payload, headers={"Authorization": f"Bearer {key}"})
        if resp.status_code == 400 and "thinking" in payload:
            payload.pop("thinking")
            resp = await client.post(url, json=payload, headers={"Authorization": f"Bearer {key}"})
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]


def _ocr_page(png: bytes, page_no: int) -> str:
    return _ocr_via_vllm(png, f"page_{page_no}.png")


def _validate_upload_path(file_path: str) -> str | None:
    """Real path when file_path points at a file inside UPLOAD_DIR — the
    payload otherwise carries arbitrary server paths."""
    real = os.path.realpath(file_path)
    root = os.path.realpath(UPLOAD_DIR)
    if real.startswith(root + os.sep) and os.path.isfile(real):
        return real
    return None


_ASK_FOR_FILE = "请发送银行/信用卡的月结单 PDF 或账单/账本文件（CSV/Excel），我来帮你对账。"
_RECOVERABLE_EXTS = frozenset({".pdf", ".csv", ".xlsx", ".xls"})
_RECOVER_YES_WORDS = frozenset(
    {"用", "用它", "用它继续", "继续", "是", "是的", "对", "好", "好的", "可以", "嗯", "yes", "y"})


def _ago_text(then: datetime) -> str:
    mins = max(0, int((datetime.utcnow() - then).total_seconds() // 60))
    return f"{mins} 分钟前" if mins < 60 else f"{mins // 60} 小时前"


def _recent_file_offer(uid) -> tuple[str, str] | None:
    """Latest still-on-disk bill/statement upload inside the recovery
    window as (offer text, real path); None when nothing qualifies.
    Receipts (images) never qualify — the offer is confirm-gated, the file
    is never silently re-attached."""
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        return None
    cutoff = datetime.utcnow() - timedelta(hours=agent_settings.file_recover_window_h)
    db = _get_session()
    try:
        rows = (db.query(ChatMessage)
                .filter(ChatMessage.user_id == uid, ChatMessage.role == "user",
                        ChatMessage.image_url.isnot(None),
                        ChatMessage.created_at >= cutoff)
                .order_by(ChatMessage.id.desc()).limit(10).all())
    finally:
        db.close()
    for row in rows:
        name = os.path.basename(row.image_url)
        ext = os.path.splitext(name)[1].lower()
        if ext not in _RECOVERABLE_EXTS:
            continue
        real = _validate_upload_path(os.path.join(UPLOAD_DIR, name))
        if real is None:
            continue
        short = name[:8] + "…" + ext
        kind = "月结单 PDF" if ext == ".pdf" else "账单/账本文件"
        return (f"检测到你 {_ago_text(row.created_at)}上传过一份{kind}（{short}），"
                f"要用它继续对账吗？回复「用」继续，或重新发一份新的。", real)
    return None


def _num_key(s: str | None) -> str:
    """Comparison key for card/account numbers: spaces AND dashes out —
    "123-456789-001" == "123456789001" == "4557 2810…" variants."""
    return re.sub(r"[\s-]", "", (s or "").strip().upper())


def _orphan_entries(entries, accounts_by_currency: dict[str, Account]) -> list:
    """Statement legs whose currency has no same-number account — 换汇腿:
    listed as un-reconciled, never recorded (no account would be right)."""
    covered = set(accounts_by_currency)
    return [e for e in entries if e.currency and e.currency not in covered and not e.suspect]


def _sole_llm_name(l2: dict) -> str | None:
    """Single L2 answer → its name. The normalizer keys by menu ordinal
    (the target's position in the candidate list), not by 1 — and zero or
    several answers are ambiguous for a single-name question → None."""
    return next(iter(l2.values())) if len(l2) == 1 else None


def _resolve_statement_accounts(
    db, uid: int, normalized, note_hint: str,
) -> tuple[dict[str, Account], list, Account | None] | dict:
    """Number-first account resolution (design §3.2b).

    Returns (accounts_by_currency, orphan_entries, primary_account) on
    success, or an interrupt dict when the user must be asked.
    """
    accounts = (
        db.query(Account)
        .filter(Account.user_id == uid, Account.off_book.is_(False))
        .order_by(Account.id)
        .all()
    )
    if not accounts:
        return {"reply": "你还没有账户，先创建一个再对账，例如「新建账户 汇丰Red HKD」。", "intent": "parse_statement"}

    by_number = [a for a in accounts if normalized.number and _num_key(a.number) == _num_key(normalized.number)]

    if not by_number and note_hint:
        hinted = _resolve_account(db, note_hint, uid)[0]
        if hinted is not None:
            by_number = [hinted]   # explicit user word outranks asking
    if not by_number:
        return _ask_account_interrupt(accounts, normalized)

    if normalized.is_credit_card:
        # one card, possibly multi-currency charges — currency never splits it
        first_cur = (normalized.entries[0].currency or "").upper() if normalized.entries else ""
        primary = next((a for a in by_number if (a.default_currency or "").upper() == first_cur),
                       by_number[0])
        if len(by_number) > 1 and primary is by_number[0] and (by_number[0].default_currency or "").upper() != first_cur:
            return _ask_account_interrupt(accounts, normalized)
        return {c: primary for c in {e.currency for e in normalized.entries if e.currency}}, [], primary

    # bank: split per entry currency; currencies without a same-number
    # account of that currency are orphans (换汇腿) — listed, never recorded
    accounts_by_currency: dict[str, Account] = {}
    orphans = []
    for e in normalized.entries:
        cur = e.currency
        if not cur or cur in accounts_by_currency:
            continue
        matches = [a for a in by_number if a.default_currency.upper() == cur]
        if len(matches) > 1:
            # same number AND same currency twice (typo duplicates) — picking
            # one silently could write to the wrong account; ask instead
            return _ask_account_interrupt(accounts, normalized)
        if matches:
            accounts_by_currency[cur] = matches[0]
    orphans = _orphan_entries(normalized.entries, accounts_by_currency)
    if not accounts_by_currency:
        return _ask_account_interrupt(accounts, normalized)
    primary = next(iter(accounts_by_currency.values()))
    return accounts_by_currency, orphans, primary


def _ask_account_interrupt(accounts: list, normalized) -> dict:
    cur = next((e.currency for e in normalized.entries if e.currency), None)
    warn = ""
    if cur:
        if all((a.default_currency or "").upper() != cur for a in accounts):
            warn = f"\n注意：账单货币是 {cur}，你的账户货币都不同（双币卡可忽略）。"
    names = "、".join(a.name for a in accounts[:12])
    return {
        "intent": "parse_statement",
        "preliminary_data": {},
        "pending_interrupt_reason": f"这份月结单（{normalized.bank or '未知银行'}）是哪个账户的？\n可用账户：{names}{warn}\n回复账户名即可。",
        "interrupt_payload": {"options": [{"label": a.name, "value": a.name} for a in accounts[:6]]},
    }


_FX_DEPOSIT_LABELS = frozenset({"DEPOSIT", "存款", "存入", "CASH DEPOSIT"})


def func_lower_name(text: str):
    from sqlalchemy import func
    return func.lower(Ledger.name) == (text or "").strip().lower()


def _ledger_answer_or_rescan(db, uid: int, note: str, pending: str | None):
    """Ledger named by the reply; on a name miss, a unique same-currency
    ledger created AFTER the ask (「已新建」 via the UI) — name matching
    alone can never discover it. Ambiguous (several same-currency) stays
    None and keeps asking."""
    answered = db.query(Ledger).filter(Ledger.owner_id == uid,
                                       func_lower_name(note)).first()
    if answered is None and pending:
        same = [lg for lg in db.query(Ledger).filter(Ledger.owner_id == uid).all()
                if (lg.currency or "").upper() == (pending or "").upper()]
        if len(same) == 1:
            answered = same[0]
    return answered


def _ledger_ask_for(db, uid: int, currencies: list[str]):
    """Re-ask for the first still-unresolved currency in a ledger round."""
    if not currencies:
        return None
    from collections import defaultdict
    by_cur: dict[str, list[Ledger]] = defaultdict(list)
    for lg in db.query(Ledger).filter(Ledger.owner_id == uid).all():
        by_cur[(lg.currency or "").upper()].append(lg)
    cur = currencies[0]
    lgs = by_cur.get(cur, [])
    all_ledgers = db.query(Ledger).filter(Ledger.owner_id == uid).order_by(Ledger.id).all()
    if lgs:
        names = "、".join(l.name for l in lgs)
        msg = f"月结单的 {cur} 交易记到哪个账本？（有 {names}）\n回复账本名即可。"
        options = [{"label": l.name, "value": l.name} for l in lgs[:6]]
    else:
        names = "、".join(l.name for l in all_ledgers[:10]) or "（无账本）"
        msg = f"月结单的 {cur} 交易记到哪个账本？你没有 {cur} 账本（可回复任一账本名，或先去新建）。\n现有账本：{names}"
        options = [{"label": l.name, "value": l.name} for l in all_ledgers[:6]]
    return {
        "intent": "parse_statement",
        "pending_interrupt_reason": msg,
        "interrupt_payload": {"options": options},
    }


def _find_fx_pairs(
    db, uid: int, normalized: NormalizedStatement, match: MatchResult,
    accounts_by_currency: dict[str, Account],
) -> tuple[list[dict], set[int]]:
    """Cross-currency expense+income legs on the same day group → one
    suggested transfer. Signal: kind=fx on either leg, or a bare DEPOSIT
    income leg (banks print the FCY side as just "DEPOSIT").

    Returns (suggestions, consumed_leg_ids); an already-recorded transfer
    with the same amounts on the same account pair consumes its legs
    silently — no suggestion, no missing."""
    suggestions: list[dict] = []
    consumed: set[int] = set()

    def _existing_transfer(from_acc_id, to_acc_id, out_leg, in_leg):
        q = db.query(Transaction).filter(
            Transaction.user_id == uid,
            Transaction.type == "transfer",
            Transaction.account_id == from_acc_id,
            Transaction.to_account_id == to_acc_id,
            Transaction.original_amount == out_leg.amount,
            Transaction.to_amount == in_leg.amount,
        )
        if out_leg.date:
            lo = datetime.combine(out_leg.date - timedelta(days=2), time.min)
            hi = datetime.combine(out_leg.date + timedelta(days=2), time.max)
            q = q.filter(Transaction.txn_date >= lo, Transaction.txn_date <= hi)
        return q.first() is not None

    for out_leg in match.missing:
        if out_leg.type != "expense" or id(out_leg) in consumed:
            continue
        for in_leg in match.missing:
            if in_leg.type != "income" or id(in_leg) in consumed or in_leg is out_leg:
                continue
            if not out_leg.currency or not in_leg.currency or out_leg.currency == in_leg.currency:
                continue
            if out_leg.date and in_leg.date and _days_apart(out_leg.date, in_leg.date) > 1:
                continue
            from_acc = accounts_by_currency.get(out_leg.currency)
            to_acc = accounts_by_currency.get(in_leg.currency)
            if from_acc is None or to_acc is None:
                continue
            fx_signal = (
                out_leg.kind == "fx" or in_leg.kind == "fx"
                or (in_leg.merchant or "").strip().upper() in _FX_DEPOSIT_LABELS
            )
            if not fx_signal:
                continue
            consumed.update({id(out_leg), id(in_leg)})
            if _existing_transfer(from_acc.id, to_acc.id, out_leg, in_leg):
                break   # already booked — legs reconcile silently; out_leg is spent
            suggestions.append({
                "date": out_leg.date or in_leg.date,
                "from_currency": out_leg.currency, "to_currency": in_leg.currency,
                "from_amount": str(out_leg.amount), "to_amount": str(in_leg.amount),
                "from_account_id": from_acc.id, "to_account_id": to_acc.id,
                "from_account": from_acc.name, "to_account": to_acc.name,
                "from_merchant": out_leg.merchant, "to_merchant": in_leg.merchant,
            })
            break
    return suggestions, consumed


def _resolve_statement_ledgers(
    db, uid: int, currencies: list[str],
) -> tuple[dict[str, int], dict | None]:
    """Ledger per statement currency, decoupled from the ACTIVE ledger.

    Unique same-currency ledger wins silently; zero or several → an ask
    interrupt for the FIRST problem currency (asked_count loop covers the
    rest). Returns (ledgers, interrupt_or_None)."""
    from collections import defaultdict

    by_cur: dict[str, list[Ledger]] = defaultdict(list)
    for lg in db.query(Ledger).filter(Ledger.owner_id == uid).all():
        by_cur[(lg.currency or "").upper()].append(lg)

    ledgers: dict[str, int] = {}
    for cur in currencies:
        lgs = by_cur.get(cur, [])
        if len(lgs) == 1:
            ledgers[cur] = lgs[0].id
        elif len(lgs) > 1:
            names = "、".join(l.name for l in lgs)
            return ledgers, {
                "intent": "parse_statement",
                "pending_interrupt_reason": (
                    f"月结单的 {cur} 交易记到哪个账本？（有 {names}）\n回复账本名即可。"
                ),
                "interrupt_payload": {"options": [
                    {"label": l.name, "value": l.name} for l in lgs[:6]
                ]},
            }
    missing = [c for c in currencies if c not in ledgers]
    if missing:
        cur = missing[0]
        all_ledgers = db.query(Ledger).filter(Ledger.owner_id == uid).order_by(Ledger.id).all()
        names = "、".join(l.name for l in all_ledgers[:10]) or "（无账本）"
        return ledgers, {
            "intent": "parse_statement",
            "pending_interrupt_reason": (
                f"月结单的 {cur} 交易记到哪个账本？你没有 {cur} 账本（可回复任一账本名，或先去新建）。\n"
                f"现有账本：{names}"
            ),
            "interrupt_payload": {"options": [
                {"label": l.name, "value": l.name} for l in all_ledgers[:6]
            ]},
        }
    return ledgers, None


def _entry_line(entry) -> str:
    date = entry.date.isoformat() if entry.date else "?"
    return f"{date} {entry_label(entry, '未知商户')} {entry.amount} {entry.currency or '?'}"


def _letter_keys(count: int) -> list[str]:
    """A..Z, AA..AZ, BA.. — spreadsheet columns; a busy month's fill
    candidates alone can exceed 26, and an exhausted pool used to crash the
    report (StopIteration)."""
    keys = []
    n = 0
    while len(keys) < count:
        n += 1
        s, k = "", n
        while k:
            k, r = divmod(k - 1, 26)
            s = chr(65 + r) + s
        keys.append(s)
    return keys


def _serialize_payload(
    normalized: NormalizedStatement, match: MatchResult,
    accounts_by_currency: dict[str, Account], primary: Account | None,
) -> dict:
    """Everything the 5b action round needs, kept in pending (in-memory)."""
    fixes = []
    fills = []
    keys = _letter_keys(len(match.mismatches) + len(match.enrichment))
    for key, m in zip(keys, match.mismatches):
        if m.kind == "account":
            target = accounts_by_currency.get(m.entry.currency) or primary
            fix = {"account_id": target.id if target else None}
            where = f"「{m.txn.account_name}」" if m.txn.account_name else "其他账户"
            m.detail = (f"记录挂在{where}，月结单显示应为"
                        f"「{target.name if target else '?'}」（#{m.txn.id}）")
        else:
            fix = dict(m.fix)
        fixes.append({
            "key": key, "kind": m.kind, "txn_id": m.txn.id,
            "fix": fix, "detail": m.detail,
        })
    for key, c in zip(keys[len(match.mismatches):], match.enrichment):
        fills.append({
            "key": key, "txn_id": c.txn.id,
            "mode": c.mode, "merchant": c.merchant,
        })
    return {
        "stage": "actions",
        "accounts": {cur: {"id": a.id, "name": a.name} for cur, a in accounts_by_currency.items()},
        "primary_id": primary.id if primary else None,
        "account_id": primary.id if primary else None,   # legacy single-account key
        "account_name": primary.name if primary else None,
        "period": [
            normalized.period_start.isoformat() if normalized.period_start else None,
            normalized.period_end.isoformat() if normalized.period_end else None,
        ],
        "missing": [
            {
                "type": e.type, "amount": e.amount, "currency": e.currency,
                "date": e.date, "merchant": e.merchant, "notes": e.notes,
            }
            for e in match.missing
        ],
        "fixes": fixes,
        "fills": fills,
    }


def _build_report(
    normalized: NormalizedStatement, match: MatchResult,
    accounts_by_currency: dict[str, Account], primary: Account | None,
    orphan_entries: list, pages_truncated: bool, text_truncated: bool = False,
    fx_suggestions: list | None = None, fx_already: int = 0,
) -> str:
    fx_suggestions = fx_suggestions or []
    accounts_desc = "、".join(f"{a.name}({cur})" for cur, a in accounts_by_currency.items()) \
        or (primary.name if primary else "?")
    head = f"🔍 月结单对账（{accounts_desc}"
    if normalized.bank:
        head += f" · {normalized.bank}"
    if normalized.number:
        head += f" ·· {_num_key(normalized.number)[-6:]}"
    if normalized.period_start and normalized.period_end:
        head += f"，{normalized.period_start}~{normalized.period_end}"
    head += "）"
    lines = [head]

    if pages_truncated:
        lines.append(f"⚠️ 页数超限，仅处理了前 {agent_settings.reconcile_max_pages} 页")
    if text_truncated:
        lines.append(f"⚠️ 转录超长，仅解析了前 {_MAX_LLM_CHARS} 字符，尾部交易可能未核对")
    if normalized.truncated_entries:
        lines.append(f"⚠️ 条目超过上限，仅对账前 {agent_settings.reconcile_max_entries} 条")

    total = (len(match.matched) + len(match.missing) + len(match.mismatches)
             + len(match.uncertain) + len(fx_suggestions) + fx_already)
    matched_n = len(match.matched) + fx_already
    lines.append(f"✅ 已记录 {matched_n} 笔" + (f"（共核对 {total} 笔）" if total else ""))

    payload = _serialize_payload(normalized, match, accounts_by_currency, primary)
    plain_fixes = [f for f in payload["fixes"] if f["kind"] != "fx_transfer"]
    if plain_fixes:
        lines.append(f"✏️ 疑似记错 {len(plain_fixes)} 笔：")
        for f in plain_fixes:
            verb = "删" if f["kind"] == "duplicate" else "改"
            lines.append(f"  {f['key']}. {f['detail']} → 「{verb}{f['key']}」")
    if fx_suggestions:
        lines.append(f"🔁 疑似换汇转账 {len(fx_suggestions)} 笔（不同币种的支出+存入配对）：")
        base = len(plain_fixes) + len(payload.get("fills") or [])
        for i, s in enumerate(fx_suggestions):
            key = _letter_keys(base + i + 1)[-1]
            lines.append(
                f"  {key}. {s['date'].isoformat() if s['date'] else '?'} "
                f"支出 {s['from_amount']} {s['from_currency']}（{s['from_merchant'] or '外汇支出'}）"
                f"+ 存入 {s['to_amount']} {s['to_currency']}"
                f"→ 记为转账 {s['from_account']}→{s['to_account']}「转{key}」"
            )
    if match.missing:
        lines.append(f"🕳 疑似漏记 {len(match.missing)} 笔：")
        for i, e in enumerate(match.missing, 1):
            lines.append(f"  {i}. {_entry_line(e)}")
    if payload["fills"]:
        lines.append(f"📄 可补充商户 {len(payload['fills'])} 笔：")
        for f in payload["fills"]:
            action = "填入" if f["mode"] == "fill" else "notes 追加"
            lines.append(f"  {f['key']}. #{f['txn_id']} {action}「{f['merchant']}」")
    for e, reason in match.uncertain:
        lines.append(f"❓ 待确认：{_entry_line(e)}（{reason}）")
    if match.reverse_diff:
        lines.append(f"💡 账上有、账单没有 {len(match.reverse_diff)} 笔（可能未入账或记在别的账户）：")
        for t, label in match.reverse_diff[:8]:
            lines.append(f"  · {t.txn_date} {t.merchant or t.title or '?'} {t.amount} {t.currency}（{_LABELS_CN.get(label, label)}）")
    if normalized.excluded:
        lines.append(f"⚠️ 未核对 {len(normalized.excluded)} 笔（还款/手续费/利息是转账或专项语义，不进收支匹配）：")
        for e in normalized.excluded[:8]:
            kind_cn = {"repayment": "还款", "fee": "手续费", "interest": "利息"}.get(e.kind, e.kind)
            lines.append(f"  · {_entry_line(e)}（{kind_cn}）")
        if len(normalized.excluded) > 8:
            lines.append(f"  …另有 {len(normalized.excluded) - 8} 笔")

    if orphan_entries:
        lines.append(f"⚠️ 未核对（币种无对应账户）{len(orphan_entries)} 笔（换汇/外币腿，不进补记建议）：")
        for e in orphan_entries[:8]:
            lines.append(f"  · {_entry_line(e)}")

    actionable = bool(match.missing or payload["fixes"] or payload["fills"])
    if actionable:
        lines.append(
            "回复操作：「1 2」补记漏记；「改A」修正记错；「删B」删重复；「填C」补充商户；"
            "也可「全部补记」或「忽略」"
        )
    return "\n".join(lines)


async def parse_statement_node(state: dict) -> dict:
    data = merge_resume_fields(state)
    stage = data.get("stage")

    # the action round executes against the parked payload — no file
    # needed. Import rounds park "import_actions" (their payload carries
    # per-entry accounts and month grammar the PDF executor lacks) and
    # must dispatch to the import node BEFORE the extension routing.
    if stage == "actions":
        return await _execute_actions(state, data)
    if stage == "import_actions":
        return await import_ledger_node(state)

    file_path = state.get("file_path")
    if not file_path:
        if stage == "file_recover":
            cand = data.get("recover_candidate") or ""
            text = (state.get("text") or "").strip()
            real = _validate_upload_path(cand) if text in _RECOVER_YES_WORDS and cand else None
            if real is not None:
                # replay the recovered upload as if freshly sent; the yes-word
                # itself must not leak in as a file note. asked_count resets —
                # the replay is a NEW walk and must not inherit the dead
                # walk's ask budget (which suppressed its mapping rounds)
                inner = await parse_statement_node(
                    {**state, "file_path": real, "text": "",
                     "hitl_data": None, "preliminary_data": None,
                     "asked_count": 0})
                # the file must ride the returned interrupt into the parked
                # state — later HITL rounds resume from that state, not here
                return {**inner, "file_path": real}
            return {"reply": _ASK_FOR_FILE, "intent": "parse_statement"}
        offer = _recent_file_offer(state.get("user_id")) if stage is None else None
        if offer is not None:
            reason, cand = offer
            return {
                "intent": "parse_statement",
                "preliminary_data": {"stage": "file_recover",
                                     "recover_candidate": cand},
                "pending_interrupt_reason": reason,
                "interrupt_payload": {"options": [
                    {"label": "用它继续", "value": "用"},
                    {"label": "不用，重发", "value": "不用"},
                ]},
            }
        return {"reply": _ASK_FOR_FILE, "intent": "parse_statement"}

    real = _validate_upload_path(file_path)
    if real is None:
        return {"reply": "收到的文件无效，请通过聊天窗口重新上传 PDF 或 CSV/Excel 文件。", "intent": "parse_statement"}

    # tabular ledger/bill exports take the import pipeline, not the PDF one
    if os.path.splitext(real)[1].lower() in TABULAR_IMPORT_EXTS:
        return await import_ledger_node({**state, "file_path": real})

    asked = state.get("asked_count", 0)
    user_note = (state.get("text") or "").strip()
    pages_truncated = bool(data.get("pages_truncated"))
    text_truncated = bool(data.get("text_truncated"))

    # ── password round: the user's text IS the password ──
    password = data.get("password")
    if stage == "password":
        password = user_note

    # ── extraction (skipped when the account round already carries it) ──
    extraction = data.get("extraction")
    normalized: NormalizedStatement | None = None
    if extraction is None:
        result = extract_pdf_text(
            real, password,
            ocr_page_fn=_ocr_page,
            max_pages=agent_settings.reconcile_max_pages,
        )
        if result.needs_pass:
            if stage == "password":
                # one retry spent — give up rather than loop on wrong passwords
                return {"reply": "密码仍不正确。请下载无密码版的月结单再上传。", "intent": "parse_statement"}
            return {
                "intent": "parse_statement",
                "asked_count": asked + 1,
                "preliminary_data": {"stage": "password"},
                "pending_interrupt_reason": "这份月结单 PDF 设有密码，请直接回复打开密码（常见为证件号或生日）：",
            }
        if not result.text.strip():
            return {"reply": "无法从这份 PDF 提取到文字（扫描件 OCR 失败或文件损坏），请重试或换一份。", "intent": "parse_statement"}
        pages_truncated = result.truncated
        text_truncated = len(result.text) > _MAX_LLM_CHARS

        note_text = user_note if stage != "password" else ""  # the password is never a hint
        note_block = f"\n\n用户随文件附言：{note_text}\n（附言可能是对账账户提示，供 statement_meta.bank 参考）\n" if note_text else ""
        raw_text = result.text[:_MAX_LLM_CHARS]
        extraction = _safe_json(await _llm_extract_raw(STATEMENT_EXTRACTION_PROMPT + note_block + "\n\nPDF文本：\n" + raw_text))
        if not extraction:
            return {"reply": "无法解析这份月结单的内容，请重试或换一份。", "intent": "parse_statement"}
    else:
        raw_text = None

    normalized = normalize_statement_entries(
        extraction, max_entries=agent_settings.reconcile_max_entries
    )
    # balance-check failures usually mean merged rows (same-date groups) —
    # one evidence-backed repair round beats shipping a wrong report
    if raw_text and any(e.balance_mismatch for e in normalized.entries):
        mismatched = [e for e in normalized.entries if e.balance_mismatch]
        nudge = (
            STATEMENT_EXTRACTION_PROMPT
            + f"\n\n注意：你上一轮的输出未通过余额校验——以下条目的金额与余额变动对不上（可能把同一日期组的多笔并成了一笔或漏了行）：\n"
            + "\n".join(f"- {_entry_line(e)}" for e in mismatched[:5])
            + "\n请重新逐行提取：金额列每个数字单元格都是一笔独立交易（余额只在组末行打印时，组内其他金额行也是独立交易）。\n\nPDF文本：\n"
            + raw_text
        )
        try:
            fixed = _safe_json(await _llm_extract_raw(nudge))
            if fixed:
                fixed_norm = normalize_statement_entries(
                    fixed, max_entries=agent_settings.reconcile_max_entries
                )
                if (len(fixed_norm.entries) >= len(normalized.entries)
                        and sum(1 for e in fixed_norm.entries if e.balance_mismatch) < len(mismatched)):
                    # a repair may only win by fixing flags without dropping rows
                    extraction, normalized = fixed, fixed_norm
        except Exception as exc:
            logger.warning("statement_repair_failed", error=str(exc))
    if not normalized.entries and not normalized.excluded:
        return {"reply": "这份 PDF 只有组合摘要、没有交易明细。请下载含「Transaction History / 交易明细」的完整月结单再试。", "intent": "parse_statement"}

    # ── account resolution: number match → per-currency split → ask ──
    db = _get_session()
    try:
        if stage == "account":
            answered = _resolve_account(db, user_note, state.get("user_id"))[0]
            if answered is None and user_note:
                # prose answer（「就用那张红色的汇丰卡」）— one L2 pass onto
                # an account name; a miss keeps the re-ask/give-up path
                l2 = await _normalize_answers_llm(
                    user_note,
                    [a.name for a in db.query(Account).filter(
                        Account.user_id == state.get("user_id"),
                        Account.off_book.is_(False)).all()],
                    "account")
                sole = _sole_llm_name(l2)
                if sole:
                    answered = _resolve_account(db, sole, state.get("user_id"))[0]
            if answered is None:
                # runtime bumps asked_count again on each save — threshold 3
                # leaves two real attempts before giving up
                if asked >= 3:
                    return {"reply": "还是没能对上账户，请先「新建账户」后再重新上传月结单。", "intent": "parse_statement"}
                interrupt = _ask_account_interrupt(
                    [a for a in db.query(Account).filter(
                        Account.user_id == state.get("user_id"),
                        Account.off_book.is_(False)).order_by(Account.id).all()],
                    normalized)
                interrupt["asked_count"] = asked + 1
                interrupt["preliminary_data"] = {
                    "stage": "account", "extraction": extraction, "password": password,
                    "pages_truncated": pages_truncated, "text_truncated": text_truncated,
                }
                return interrupt
            resolved = {c: answered for c in {e.currency for e in normalized.entries if e.currency}}, [], answered
        elif stage == "ledger" and data.get("accounts") is not None:
            # accounts were resolved before the ledger ask; the ledger answer
            # is never an account hint — rebuild instead of re-resolving
            carried = {c: db.get(Account, aid) for c, aid in data["accounts"].items()}
            accounts_by_currency = {c: a for c, a in carried.items() if a is not None and not a.off_book}
            primary = db.get(Account, data["primary_id"]) if data.get("primary_id") else None
            if primary is None and accounts_by_currency:
                primary = next(iter(accounts_by_currency.values()))
            resolved = (accounts_by_currency,
                        _orphan_entries(normalized.entries, accounts_by_currency), primary)
        else:
            note_hint = user_note if stage != "password" else ""   # the password is never a hint
            resolution = _resolve_statement_accounts(db, state.get("user_id"), normalized, note_hint)
            if "pending_interrupt_reason" in resolution and note_hint:
                # prose hint the resolver can't match（「就用那张红色的汇丰卡」）—
                # one L2 pass onto an account name; a miss just re-asks
                l2 = await _normalize_answers_llm(
                    note_hint,
                    [a.name for a in db.query(Account).filter(
                        Account.user_id == state.get("user_id"),
                        Account.off_book.is_(False)).all()],
                    "account")
                sole = _sole_llm_name(l2)
                if sole:
                    resolution = _resolve_statement_accounts(
                        db, state.get("user_id"), normalized, sole)
            if "pending_interrupt_reason" in resolution or "reply" in resolution:
                if "reply" in resolution:
                    return resolution
                # carry the extraction so the resume never re-runs the LLM
                resolution["asked_count"] = asked + 1
                resolution["preliminary_data"] = {
                    "stage": "account", "extraction": extraction, "password": password,
                    "pages_truncated": pages_truncated, "text_truncated": text_truncated,
                }
                return resolution
            resolved = resolution
        accounts_by_currency, orphan_entries, primary = resolved
        account_ids = {a.id for a in accounts_by_currency.values()}
        if primary is not None:
            account_ids.add(primary.id)
        if orphan_entries:
            # orphan legs never enter matching — identity-based (field-equal
            # rows like duplicate 5.37 charges must not be swept along)
            orphan_ids = {id(e) for e in orphan_entries}
            normalized.entries = [e for e in normalized.entries if id(e) not in orphan_ids]
        match = match_statement(
            db, state.get("user_id"), normalized, account_ids,
            date_buffer_days=agent_settings.reconcile_date_buffer_days,
            post_date_buffer_days=agent_settings.reconcile_post_date_buffer_days,
            merchant_threshold=agent_settings.merchant_fuzzy_threshold,
            reverse_diff_account_ids=account_ids,
        )

        # ledgers by statement currency — decoupled from the ACTIVE ledger;
        # ambiguous/missing currencies ask before the report
        stage_carry = data if stage == "ledger" else {}
        if stage == "ledger":
            pending = stage_carry.get("pending_currency")
            answered = _ledger_answer_or_rescan(
                db, state.get("user_id"), user_note, pending)
            if answered is None and user_note:
                # prose ledger answer（「记到港币那本好了」）— one L2 pass onto
                # a ledger name; a miss falls through to the re-ask/give-up
                l2 = await _normalize_answers_llm(
                    user_note,
                    [l.name for l in db.query(Ledger).filter(
                        Ledger.owner_id == state.get("user_id")).all()],
                    "ledger")
                sole = _sole_llm_name(l2)
                if sole:
                    answered = db.query(Ledger).filter(
                        Ledger.owner_id == state.get("user_id"),
                        func_lower_name(sole)).first()
            ledgers = dict(stage_carry.get("ledgers") or {})
            if answered is not None and pending:
                ledgers[pending] = answered.id
            remaining = [c for c in (stage_carry.get("pending_currencies") or []) if c not in ledgers]
            if answered is None or remaining:
                # runtime bumps asked_count again on each save — threshold 3
                # leaves two real attempts before giving up
                if asked >= 3:
                    return {"reply": "还是没对上账本，请先整理账本后再重新上传月结单。", "intent": "parse_statement"}
                interrupt = _ledger_ask_for(db, state.get("user_id"), remaining or [pending])
                carry = dict(stage_carry)
                if remaining:
                    carry["pending_currency"] = remaining[0]
                carry["ledgers"] = ledgers
                interrupt["asked_count"] = asked + 1
                interrupt["preliminary_data"] = carry
                return interrupt
        else:
            currencies = sorted({e.currency for e in normalized.entries if e.currency})
            ledgers, ask = _resolve_statement_ledgers(db, state.get("user_id"), currencies)
            if ask is not None:
                pending_all = [c for c in currencies if c not in ledgers]
                ask["asked_count"] = asked + 1
                ask["preliminary_data"] = {
                    "stage": "ledger", "ledgers": ledgers,
                    "pending_currencies": pending_all,
                    "pending_currency": pending_all[0],
                    "extraction": extraction, "password": password,
                    "pages_truncated": pages_truncated, "text_truncated": text_truncated,
                    "accounts": {c: a.id for c, a in accounts_by_currency.items()},
                    "primary_id": primary.id if primary else None,
                }
                return ask

        fx_suggestions, fx_consumed = _find_fx_pairs(
            db, state.get("user_id"), normalized, match, accounts_by_currency
        )
        fx_already = (len(fx_consumed) // 2) - len(fx_suggestions)
        if fx_consumed:
            match.missing = [e for e in match.missing if id(e) not in fx_consumed]
    finally:
        db.close()

    report = _build_report(normalized, match, accounts_by_currency, primary,
                           orphan_entries, pages_truncated, text_truncated,
                           fx_suggestions, fx_already)
    actionable = bool(match.missing or match.mismatches or match.enrichment or fx_suggestions)
    if not actionable:
        return {"reply": report, "intent": "parse_statement"}

    payload = _serialize_payload(normalized, match, accounts_by_currency, primary)
    payload["ledgers"] = ledgers
    keys = _letter_keys(len(payload["fixes"]) + len(payload["fills"]) + len(fx_suggestions))
    # fx suggestions join the SAME letter pool, rendered as 🔁 transfer items
    fx_fixes = []
    for key, s in zip(keys[len(payload["fixes"]) + len(payload["fills"]):], fx_suggestions):
        date = s["date"].isoformat() if s["date"] else "????-??-??"
        fx_fixes.append({
            "key": key, "kind": "fx_transfer", "txn_id": None,
            "fix": {
                "from_account_id": s["from_account_id"], "to_account_id": s["to_account_id"],
                "from_amount": s["from_amount"], "from_currency": s["from_currency"],
                "to_amount": s["to_amount"], "to_currency": s["to_currency"],
                "txn_date": date,
            },
            "detail": (f"{date} 支出 {s['from_amount']} {s['from_currency']}"
                       f"（{s['from_merchant'] or '外汇支出'}）+ 存入 {s['to_amount']} {s['to_currency']}"
                       f"（{s['to_merchant'] or 'DEPOSIT'}）→ 转账 {s['from_account']}→{s['to_account']}"),
        })
    payload["fixes"].extend(fx_fixes)
    return {
        "intent": "parse_statement",
        "asked_count": asked + 1,
        "preliminary_data": payload,
        "pending_interrupt_reason": report,
        "interrupt_payload": {"options": [
            {"label": "全部补记", "value": "全部补记"},
            {"label": "忽略", "value": "忽略"},
        ]},
    }


_ACTION_NUM = re.compile(r"^(\d+)(?:-(\d+))?$")
_ACTION_FIX = re.compile(r"^([改删转]?)([A-Z]+)$")
_ACTION_FILL = re.compile(r"^填([A-Z]+)$")
_IGNORE_WORDS = frozenset({"忽略", "忽略本次", "不用了"})


def _parse_actions(text: str, payload: dict) -> dict:
    """Parse the user's action reply against the parked payload.

    Returns {missing: set[int], fixes: dict[key→verb], fills: set[str],
    ignore: bool, bad: list[str]} — indices are 1-based over payload["missing"].
    """
    missing: set[int] = set()
    fixes: dict[str, str] = {}
    fills: set[str] = set()
    bad: list[str] = []
    ignore = False
    total = len(payload.get("missing") or [])

    tokens = re.split(r"[\s,，]+", (text or "").strip())
    for tok in tokens:
        if not tok:
            continue
        if tok in _IGNORE_WORDS:
            ignore = True
        elif tok in ("全部补记", "全部"):
            missing.update(range(1, total + 1))
        elif m := _ACTION_NUM.match(tok):
            a, b = int(m.group(1)), int(m.group(2) or m.group(1))
            if 1 <= a <= b <= total:
                missing.update(range(a, b + 1))
            else:
                bad.append(tok)
        elif m := _ACTION_FIX.match(tok):
            # bare letter (no verb prefix) resolves to the item's suggested
            # verb at execution — the report already prints 改A/删B/转C
            fixes[m.group(2)] = m.group(1) or ""
        elif m := _ACTION_FILL.match(tok):
            fills.add(m.group(1))
        else:
            bad.append(tok)
    return {"missing": missing, "fixes": fixes, "fills": fills, "ignore": ignore, "bad": bad}


def _record_missing(db, item: dict, uid: int, ledger_id, account_id, ledger_currency: str):
    """Insert one confirmed missing entry via the standard recording shape.
    Category stays NULL (未分类) — the statement says nothing about it, and
    guessing 其它 would pollute that real category."""
    amt = Decimal(str(item["amount"]))
    cur = (item.get("currency") or ledger_currency).upper()
    raw_date = item.get("date")
    txn_dt = normalize_txn_date(datetime.combine(raw_date, time.min)) if raw_date else None
    on_date = raw_date.isoformat() if raw_date and raw_date < datetime.utcnow().date() else None
    rate, base = _compute_base(amt, cur, ledger_currency, None, on_date)
    notes = "账单对账补记"
    if item.get("notes"):
        notes += f"；{item['notes']}"
    tx = Transaction(
        type=item["type"], ledger_id=ledger_id, category_id=None,
        user_id=uid, account_id=account_id,
        original_amount=amt, currency=cur,
        exchange_rate=rate, base_amount=base, base_currency=ledger_currency,
        title=(item.get("merchant") or strip_post_date_note(item.get("notes") or "")
               or "账单补记")[:120],
        merchant=(item.get("merchant") or "")[:120] or None,
        notes=notes, txn_date=txn_dt,
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    return tx


def _apply_fix(fix: dict, uid: int) -> tuple[bool, str]:
    """One confirm-gated fix. Amount/currency/date go through the standard
    update tool (base recompute + ownership); account moves are a direct
    column update; duplicates delete."""
    def _tool_ok(raw: str) -> bool:
        try:
            return bool(json.loads(raw).get("ok"))
        except (json.JSONDecodeError, AttributeError):
            return False

    if "delete" in fix:
        r = delete_transaction.invoke({"tx_id": fix["delete"], "user_id": uid})
        return _tool_ok(r), r
    if "account_id" in fix:
        db = _get_session()
        try:
            tx = db.get(Transaction, fix.get("txn_id"))
            if not tx or tx.user_id != uid:
                return False, f"Transaction not found"
            tx.account_id = fix["account_id"]
            db.commit()
            return True, f"#{tx.id}"
        except Exception as e:
            db.rollback()
            return False, str(e)
        finally:
            db.close()
    args = {"tx_id": fix.get("txn_id"), "user_id": uid}
    if "type" in fix:
        args["tx_type"] = fix["type"]
    if "currency" in fix:
        args["currency"] = fix["currency"]
    if "original_amount" in fix:
        args["original_amount"] = float(fix["original_amount"])
    if "txn_date" in fix:
        args["txn_date"] = (fix["txn_date"].isoformat()
                            if isinstance(fix["txn_date"], datetime) else fix["txn_date"])
    r = update_transaction.invoke(args)
    return _tool_ok(r), r


def _record_fx_transfer(fix: dict, uid: int, ledger_for) -> tuple[bool, int]:
    """One cross-currency transfer: OUT leg's amount/currency as the txn,
    IN leg as to_amount/to_currency verbatim (no conversion), ledger chosen
    by the OUT currency (design §3.2b)."""
    from_cur = (fix.get("from_currency") or "").upper()
    to_cur = (fix.get("to_currency") or "").upper()
    if not from_cur or not to_cur or from_cur == to_cur:
        return False, 0
    db = _get_session()
    try:
        owned = {a.id for a in db.query(Account.id).filter(
            Account.user_id == uid,
            Account.id.in_([fix.get("from_account_id"), fix.get("to_account_id")]),
        ).all()}
        if owned != {fix.get("from_account_id"), fix.get("to_account_id")}:
            return False, 0   # payload tampering / dangling FK — never write
    finally:
        db.close()
    ledger_id, ledger_currency = ledger_for(from_cur)
    amt = Decimal(str(fix["from_amount"]))
    to_amt = Decimal(str(fix["to_amount"]))
    raw_date = fix.get("txn_date")
    txn_dt = to_storage_utc(
        datetime.fromisoformat(raw_date) if isinstance(raw_date, str) else raw_date,
        agent_settings.user_timezone)
    on_date = txn_dt.date().isoformat() if txn_dt and txn_dt.date() < datetime.utcnow().date() else None
    try:
        rate, base = _compute_base(amt, from_cur, ledger_currency, None, on_date)
    except RateFetchError:
        return False, 0
    db = _get_session()
    try:
        tx = Transaction(
            type="transfer", ledger_id=ledger_id, user_id=uid,
            account_id=fix["from_account_id"], to_account_id=fix["to_account_id"],
            original_amount=amt, currency=from_cur,
            to_amount=to_amt, to_currency=to_cur,
            exchange_rate=rate, base_amount=base, base_currency=ledger_currency,
            title="月结单换汇转账", notes="账单对账补记",
            txn_date=normalize_txn_date(txn_dt) if txn_dt else None,
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)
        return True, tx.id
    except Exception as exc:
        db.rollback()
        logger.warning("fx_transfer_record_failed", error=str(exc))
        return False, 0
    finally:
        db.close()


def _apply_fill(fill: dict, uid: int) -> tuple[bool, int]:
    db = _get_session()
    try:
        tx = db.get(Transaction, fill["txn_id"])
        if not tx or tx.user_id != uid:
            return False, 0
        if fill["mode"] == "fill":
            tx.merchant = fill["merchant"][:120]
        else:  # keep both spellings — the record's own label stays untouched
            extra = f"账单商户: {fill['merchant']}"
            tx.notes = f"{tx.notes} | {extra}" if tx.notes else extra
        db.commit()
        return True, tx.id
    except Exception:
        db.rollback()
        return False, 0
    finally:
        db.close()


async def _execute_actions(state: dict, payload: dict) -> dict:
    uid = state.get("user_id")
    asked = state.get("asked_count", 0)
    ledger_id = state.get("current_ledger_id")
    ledger_currency = state.get("current_ledger_currency") or "HKD"

    missing = payload.get("missing") or []
    fixes = {f["key"]: f for f in payload.get("fixes") or []}
    fills = {f["key"]: f for f in payload.get("fills") or []}
    parsed = _parse_actions(state.get("text") or "", payload)
    if not any((parsed["missing"], parsed["fixes"], parsed["fills"])) and not parsed["ignore"]:
        # L2 op fallback for free-text replies (no remap here — labels stay
        # empty and the validator drops the op)
        ops = await _normalize_action_ops(state.get("text") or "", payload)
        if ops:
            parsed = _action_ops_to_parsed(ops)

    lines: list[str] = []
    errors: list[str] = list(parsed["bad"])
    done_missing: set[int] = set()
    done_fixes: set[str] = set()
    done_fills: set[str] = set()

    if parsed["ignore"] and (parsed["missing"] or parsed["fixes"] or parsed["fills"]):
        return {
            "intent": "parse_statement",
            "asked_count": asked + 1,
            "preliminary_data": payload,
            "pending_interrupt_reason": "「忽略」不能与其他操作混用——本轮未执行任何操作。继续回复操作，或单独回复「忽略」结束。",
        }
    if parsed["ignore"]:
        return {"reply": "已忽略本次对账。可删除原 PDF 消息以清理文件。", "intent": "parse_statement"}

    if not any((parsed["missing"], parsed["fixes"], parsed["fills"])):
        guidance = "没看懂这轮回复。可回复：序号补记（如「1 2」「1-3」）、「改A」修正、「删B」删重复、「填C」补充商户，或「忽略」。"
        return {
            "intent": "parse_statement",
            "asked_count": asked + 1,
            "preliminary_data": payload,
            "pending_interrupt_reason": guidance,
            "interrupt_payload": {"options": [
                {"label": "全部补记", "value": "全部补记"},
                {"label": "忽略", "value": "忽略"},
            ]},
        }

    # validate references before executing anything
    for key, verb in parsed["fixes"].items():
        if key not in fixes:
            errors.append(f"没有 {key} 这一项")
            continue
        if not verb:   # bare letter → suggested verb for the kind
            verb = {"duplicate": "删", "fx_transfer": "转"}.get(fixes[key]["kind"], "改")
            parsed["fixes"][key] = verb
        if fixes[key]["kind"] == "fx_transfer" and verb != "转":
            errors.append(f"{key} 是换汇转账，请用「转{key}」")
        elif fixes[key]["kind"] != "fx_transfer" and verb == "转":
            errors.append(f"「转」只用于换汇转账，{key} 请用「改{key}」或「删{key}」")
        elif verb == "删" and fixes[key]["kind"] != "duplicate":
            errors.append(f"「删」只用于重复记录，{key} 请用「改{key}」")
        elif verb == "改" and fixes[key]["kind"] == "duplicate":
            errors.append(f"{key} 是重复记录，请用「删{key}」")
    for key in parsed["fills"]:
        if key not in fills:
            errors.append(f"没有 {key} 这一项")
    if parsed["missing"] and not ledger_id:
        return {"reply": "找不到当前账本，无法补记。请先切换到目标账本再回复。", "intent": "parse_statement"}

    accounts_map = payload.get("accounts") or {}

    def _account_id_for(item: dict) -> int | None:
        acc = accounts_map.get(item.get("currency"))
        if acc:
            return acc["id"]
        return payload.get("primary_id") or payload.get("account_id")

    # ledgers were resolved per statement currency at report time (H1:
    # decoupled from the active ledger); the active pair is only a legacy
    # fallback for pendings parked before that resolution existed
    payload_ledgers: dict = payload.get("ledgers") or {}

    def _ledger_for(currency: str | None) -> tuple[int, str]:
        cur = (currency or "").upper()
        lg_id = payload_ledgers.get(cur)
        if lg_id:
            ledger_db = _get_session()
            try:
                lg = ledger_db.get(Ledger, lg_id)
                if lg is not None:
                    return lg.id, lg.currency
            finally:
                ledger_db.close()
        return ledger_id, ledger_currency

    if parsed["missing"]:
        db = _get_session()
        try:
            recorded = []
            for idx in sorted(parsed["missing"]):
                item = missing[idx - 1]
                item_ledger_id, item_ledger_currency = _ledger_for(item.get("currency"))
                try:
                    tx = _record_missing(
                        db, item, uid, item_ledger_id,
                        _account_id_for(item), item_ledger_currency,
                    )
                except RateFetchError:
                    # 宁可不补不可错折算 — same discipline as the import walk
                    errors.append(f"第 {idx} 笔汇率不可得，未补记（留在漏记清单）")
                    continue
                recorded.append(f"#{tx.id} {missing[idx - 1].get('merchant') or ''}")
                done_missing.add(idx)
            if recorded:
                lines.append(f"✅ 已补记 {len(recorded)} 笔（分类默认「未分类」，可稍后修改）：" + "、".join(recorded))
        except Exception as e:
            db.rollback()
            errors.append(f"补记失败: {e}")
        finally:
            db.close()

    for key, verb in parsed["fixes"].items():
        item = fixes.get(key)
        if item is None:
            continue
        kind = item["kind"]
        valid = (
            (verb == "改" and kind not in ("duplicate", "fx_transfer"))
            or (verb == "删" and kind == "duplicate")
            or (verb == "转" and kind == "fx_transfer")
        )
        if not valid:
            continue  # already reported above
        if verb == "转":
            ok, tx_id = _record_fx_transfer(item["fix"], uid, _ledger_for)
            if ok:
                done_fixes.add(key)
                lines.append(f"🔁 已记转账 {key}：#{tx_id} {item['detail']}")
            else:
                errors.append(f"{key} 转账失败")
            continue
        fix = dict(item["fix"])
        fix["txn_id"] = item["txn_id"]
        ok, detail = _apply_fix(fix, uid)
        if ok:
            done_fixes.add(key)
            verb_cn = "已删除" if kind == "duplicate" else "已修正"
            lines.append(f"{verb_cn} {key}：#{item['txn_id']} {item['detail']}")
        else:
            errors.append(f"{key} 执行失败: {detail}")

    for key in parsed["fills"]:
        item = fills.get(key)
        if item is None:
            continue
        ok, tx_id = _apply_fill(item, uid)
        if ok:
            done_fills.add(key)
            action = "已填入商户" if item["mode"] == "fill" else "已在备注追加账单商户"
            lines.append(f"📄 {key} {action}（#{tx_id}）")
        else:
            errors.append(f"{key} 执行失败")

    if errors:
        lines.append("❌ 未执行：" + "；".join(errors))

    remaining_missing = [m for i, m in enumerate(missing, 1) if i not in done_missing]
    remaining_fixes = [f for f in payload.get("fixes") or [] if f["key"] not in done_fixes]
    remaining_fills = [f for f in payload.get("fills") or [] if f["key"] not in done_fills]
    remaining = bool(remaining_missing or remaining_fixes or remaining_fills)

    reply = "\n".join(lines)
    if not remaining:
        return {"reply": reply + "\n本次对账完成。可删除原 PDF 消息以清理文件。", "intent": "parse_statement"}

    parts = []
    if remaining_missing:
        parts.append(f"漏记 {len(remaining_missing)} 笔（序号 1-{len(remaining_missing)}）")
    if remaining_fixes:
        parts.append("修正 " + "、".join(f["key"] for f in remaining_fixes))
    if remaining_fills:
        parts.append("补商户 " + "、".join(f["key"] for f in remaining_fills))
    reply += "\n剩余可操作：" + "；".join(parts) + "。继续回复，或「忽略」结束。"
    return {
        "intent": "parse_statement",
        "asked_count": asked + 1,
        "preliminary_data": {
            "stage": "actions",
            "account_id": payload.get("account_id"),
            "account_name": payload.get("account_name"),
            "primary_id": payload.get("primary_id"),
            "accounts": payload.get("accounts"),
            "ledgers": payload.get("ledgers"),
            "period": payload.get("period"),
            "missing": remaining_missing,
            "fixes": remaining_fixes,
            "fills": remaining_fills,
        },
        "pending_interrupt_reason": reply,
        "interrupt_payload": {"options": [
            {"label": "全部补记", "value": "全部补记"},
            {"label": "忽略", "value": "忽略"},
        ]},
    }
