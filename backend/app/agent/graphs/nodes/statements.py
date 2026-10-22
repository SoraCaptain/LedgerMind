"""Statement (monthly PDF) reconcile node — extract → normalize → match → report.

Stage machine over the pending mechanism (step 5a): first run extracts and
either asks for the PDF password / statement account (HITL interrupts) or
produces the reconcile report and parks an "actions" payload for the reply
round. Step 5b parses the user's action reply (补记/改/删/填) from that
payload — every data change stays confirm-gated.
"""

import os

import httpx
from datetime import datetime, time, timedelta
from decimal import Decimal

import structlog

from app.agent.config import settings as agent_settings
from app.agent.i18n import LIST_SEP, SEP, fold_script, lang_of, tr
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
    func_lower_name,
)
from app.agent.tools.transactions_tools import (
    RateFetchError,
    _compute_base,
    _get_session,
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

# reverse-diff reason labels (service emits the canonical key)
_REVERSE_LABEL_KEYS = {
    "boundary": "st.label_boundary",
    "next_statement": "st.label_next_statement",
    "unmatched": "st.label_unmatched",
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


_RECOVERABLE_EXTS = frozenset({".pdf", ".csv", ".xlsx", ".xls"})
# file-recovery confirm words; EN twins (pin 4). The membership check folds
# Traditional input (「繼續」≡「继续」).
_RECOVER_YES_WORDS = frozenset(
    {"用", "用它", "用它继续", "继续", "是", "是的", "对", "好", "好的", "可以", "嗯",
     "yes", "y", "ok", "continue", "use it"})


def _ago_text(then: datetime, lang: str = "zh") -> str:
    mins = max(0, int((datetime.utcnow() - then).total_seconds() // 60))
    if mins < 60:
        return tr(lang, "st.mins_ago", mins=mins)
    return tr(lang, "st.hours_ago", hours=mins // 60)


def _recent_file_offer(uid, lang: str = "zh") -> tuple[str, str] | None:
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
        kind = tr(lang, "st.kind_pdf") if ext == ".pdf" else tr(lang, "st.kind_tabular")
        return (tr(lang, "st.recover_offer", ago=_ago_text(row.created_at, lang),
                   kind=kind, short=short), real)
    return None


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
    db, uid: int, normalized, note_hint: str, lang: str = "zh",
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
        return {"reply": tr(lang, "st.no_accounts"), "intent": "parse_statement"}

    by_number = [a for a in accounts if normalized.number and _num_key(a.number) == _num_key(normalized.number)]

    if not by_number and note_hint:
        hinted = _resolve_account(db, note_hint, uid)[0]
        if hinted is not None:
            by_number = [hinted]   # explicit user word outranks asking
    if not by_number:
        return _ask_account_interrupt(accounts, normalized, lang)

    if normalized.is_credit_card:
        # one card, possibly multi-currency charges — currency never splits it
        first_cur = (normalized.entries[0].currency or "").upper() if normalized.entries else ""
        primary = next((a for a in by_number if (a.default_currency or "").upper() == first_cur),
                       by_number[0])
        if len(by_number) > 1 and primary is by_number[0] and (by_number[0].default_currency or "").upper() != first_cur:
            return _ask_account_interrupt(accounts, normalized, lang)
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
            return _ask_account_interrupt(accounts, normalized, lang)
        if matches:
            accounts_by_currency[cur] = matches[0]
    orphans = _orphan_entries(normalized.entries, accounts_by_currency)
    if not accounts_by_currency:
        return _ask_account_interrupt(accounts, normalized, lang)
    primary = next(iter(accounts_by_currency.values()))
    return accounts_by_currency, orphans, primary


def _ask_account_interrupt(accounts: list, normalized, lang: str = "zh") -> dict:
    cur = next((e.currency for e in normalized.entries if e.currency), None)
    warn = ""
    if cur:
        if all((a.default_currency or "").upper() != cur for a in accounts):
            warn = tr(lang, "st.currency_warn", cur=cur)
    names = LIST_SEP[lang].join(a.name for a in accounts[:12])
    return {
        "intent": "parse_statement",
        "preliminary_data": {},
        "pending_interrupt_reason": tr(
            lang, "st.ask_account",
            bank=normalized.bank or tr(lang, "st.unknown_bank"),
            names=names, warn=warn),
        "interrupt_payload": {"options": [{"label": a.name, "value": a.name} for a in accounts[:6]]},
    }


_FX_DEPOSIT_LABELS = frozenset({"DEPOSIT", "存款", "存入", "CASH DEPOSIT"})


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


def _entry_line(entry, lang: str = "zh") -> str:
    date = entry.date.isoformat() if entry.date else "?"
    return f"{date} {entry_label(entry, tr(lang, 'st.unknown_merchant'))} {entry.amount} {entry.currency or '?'}"


def _serialize_payload(
    normalized: NormalizedStatement, match: MatchResult,
    accounts_by_currency: dict[str, Account], primary: Account | None,
    lang: str = "zh",
) -> dict:
    """Everything the 5b action round needs, kept in pending (in-memory)."""
    fixes = []
    fills = []
    keys = _letter_keys(len(match.mismatches) + len(match.enrichment))
    for key, m in zip(keys, match.mismatches):
        if m.kind == "account":
            target = accounts_by_currency.get(m.entry.currency) or primary
            fix = {"account_id": target.id if target else None}
            where = (tr(lang, "st.where_named", name=m.txn.account_name)
                     if m.txn.account_name else tr(lang, "st.where_other"))
            m.detail = tr(lang, "st.detail_account", where=where,
                          target=target.name if target else "?", tx_id=m.txn.id)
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
    fx_suggestions: list | None = None, fx_already: int = 0, lang: str = "zh",
) -> str:
    fx_suggestions = fx_suggestions or []
    accounts_desc = LIST_SEP[lang].join(f"{a.name}({cur})" for cur, a in accounts_by_currency.items()) \
        or (primary.name if primary else "?")
    head = tr(lang, "st.report_title", accounts=accounts_desc)
    if normalized.bank:
        head += f" · {normalized.bank}"
    if normalized.number:
        head += f" ·· {_num_key(normalized.number)[-6:]}"
    if normalized.period_start and normalized.period_end:
        head += tr(lang, "st.report_period", start=normalized.period_start, end=normalized.period_end)
    head += tr(lang, "st.report_end")
    lines = [head]

    if pages_truncated:
        lines.append(tr(lang, "st.warn_pages", n=agent_settings.reconcile_max_pages))
    if text_truncated:
        lines.append(tr(lang, "st.warn_chars", n=_MAX_LLM_CHARS))
    if normalized.truncated_entries:
        lines.append(tr(lang, "st.warn_entries", n=agent_settings.reconcile_max_entries))

    total = (len(match.matched) + len(match.missing) + len(match.mismatches)
             + len(match.uncertain) + len(fx_suggestions) + fx_already)
    matched_n = len(match.matched) + fx_already
    lines.append(tr(lang, "rc.recorded_n", n=matched_n)
                 + (tr(lang, "rc.total_checked", n=total) if total else ""))

    payload = _serialize_payload(normalized, match, accounts_by_currency, primary, lang)
    plain_fixes = [f for f in payload["fixes"] if f["kind"] != "fx_transfer"]
    if plain_fixes:
        lines.append(tr(lang, "rc.fixes_header", n=len(plain_fixes)))
        for f in plain_fixes:
            verb = "删" if f["kind"] == "duplicate" else "改"
            lines.append(tr(lang, "rc.fix_line", key=f["key"], verb=verb, detail=f["detail"]))
    if fx_suggestions:
        lines.append(tr(lang, "st.fx_header", n=len(fx_suggestions)))
        base = len(plain_fixes) + len(payload.get("fills") or [])
        for i, s in enumerate(fx_suggestions):
            key = _letter_keys(base + i + 1)[-1]
            lines.append(tr(
                lang, "st.fx_line",
                key=key,
                date=s["date"].isoformat() if s["date"] else "?",
                from_amount=s["from_amount"], from_cur=s["from_currency"],
                from_merchant=s["from_merchant"] or tr(lang, "st.fx_expense_default"),
                to_amount=s["to_amount"], to_cur=s["to_currency"],
                from_account=s["from_account"], to_account=s["to_account"],
            ))
    if match.missing:
        lines.append(tr(lang, "st.missing_header", n=len(match.missing)))
        for i, e in enumerate(match.missing, 1):
            lines.append(f"  {i}. {_entry_line(e, lang)}")
    if payload["fills"]:
        lines.append(tr(lang, "rc.fills_header", n=len(payload["fills"])))
        for f in payload["fills"]:
            action = tr(lang, "st.fill_action_fill") if f["mode"] == "fill" else tr(lang, "st.fill_action_note")
            lines.append(tr(lang, "st.fill_line", key=f["key"], tx_id=f["txn_id"],
                            action=action, merchant=f["merchant"]))
    for e, reason in match.uncertain:
        lines.append(tr(lang, "st.uncertain_line", line=_entry_line(e, lang), reason=reason))
    if match.reverse_diff:
        lines.append(tr(lang, "st.reverse_header", n=len(match.reverse_diff)))
        for t, label in match.reverse_diff[:8]:
            label_txt = tr(lang, _REVERSE_LABEL_KEYS[label]) if label in _REVERSE_LABEL_KEYS else label
            lines.append(f"  · {t.txn_date} {t.merchant or t.title or '?'} {t.amount} {t.currency}（{label_txt}）")
    if normalized.excluded:
        lines.append(tr(lang, "st.excluded_header", n=len(normalized.excluded)))
        kind_keys = {"repayment": "st.kind_repayment", "fee": "st.kind_fee", "interest": "st.kind_interest"}
        for e in normalized.excluded[:8]:
            kind_txt = tr(lang, kind_keys[e.kind]) if e.kind in kind_keys else e.kind
            lines.append(f"  · {_entry_line(e, lang)}（{kind_txt}）")
        if len(normalized.excluded) > 8:
            lines.append(tr(lang, "st.more_items", n=len(normalized.excluded) - 8))

    if orphan_entries:
        lines.append(tr(lang, "st.orphan_header", n=len(orphan_entries)))
        for e in orphan_entries[:8]:
            lines.append(f"  · {_entry_line(e, lang)}")

    actionable = bool(match.missing or payload["fixes"] or payload["fills"])
    if actionable:
        lines.append(tr(lang, "st.actions_guide"))
    return "\n".join(lines)


async def parse_statement_node(state: dict) -> dict:
    data = merge_resume_fields(state)
    stage = data.get("stage")
    lang = lang_of(state)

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
            real = (_validate_upload_path(cand)
                    if cand and fold_script(text).lower() in _RECOVER_YES_WORDS else None)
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
            return {"reply": tr(lang, "st.ask_for_file"), "intent": "parse_statement"}
        offer = _recent_file_offer(state.get("user_id"), lang) if stage is None else None
        if offer is not None:
            reason, cand = offer
            return {
                "intent": "parse_statement",
                "preliminary_data": {"stage": "file_recover",
                                     "recover_candidate": cand},
                "pending_interrupt_reason": reason,
                "interrupt_payload": {"options": [
                    {"label": tr(lang, "st.recover_opt_use"), "value": "用"},
                    {"label": tr(lang, "st.recover_opt_new"), "value": "不用"},
                ]},
            }
        return {"reply": tr(lang, "st.ask_for_file"), "intent": "parse_statement"}

    real = _validate_upload_path(file_path)
    if real is None:
        return {"reply": tr(lang, "st.invalid_file"), "intent": "parse_statement"}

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
                return {"reply": tr(lang, "st.password_wrong"), "intent": "parse_statement"}
            return {
                "intent": "parse_statement",
                "asked_count": asked + 1,
                "preliminary_data": {"stage": "password"},
                "pending_interrupt_reason": tr(lang, "st.ask_password"),
            }
        if not result.text.strip():
            return {"reply": tr(lang, "st.no_text"), "intent": "parse_statement"}
        pages_truncated = result.truncated
        text_truncated = len(result.text) > _MAX_LLM_CHARS

        note_text = user_note if stage != "password" else ""  # the password is never a hint
        note_block = f"\n\n用户随文件附言：{note_text}\n（附言可能是对账账户提示，供 statement_meta.bank 参考）\n" if note_text else ""
        raw_text = result.text[:_MAX_LLM_CHARS]
        extraction = _safe_json(await _llm_extract_raw(STATEMENT_EXTRACTION_PROMPT + note_block + "\n\nPDF文本：\n" + raw_text))
        if not extraction:
            return {"reply": tr(lang, "st.no_extraction"), "intent": "parse_statement"}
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
        return {"reply": tr(lang, "st.summary_only"), "intent": "parse_statement"}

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
                    return {"reply": tr(lang, "st.account_giveup"), "intent": "parse_statement"}
                interrupt = _ask_account_interrupt(
                    [a for a in db.query(Account).filter(
                        Account.user_id == state.get("user_id"),
                        Account.off_book.is_(False)).order_by(Account.id).all()],
                    normalized, lang)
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
            resolution = _resolve_statement_accounts(db, state.get("user_id"), normalized, note_hint, lang)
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
                        db, state.get("user_id"), normalized, sole, lang)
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
            lang=lang,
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
                    return {"reply": tr(lang, "st.ledger_giveup"), "intent": "parse_statement"}
                interrupt = _ledger_ask_for(db, state.get("user_id"), remaining or [pending], lang)
                carry = dict(stage_carry)
                if remaining:
                    carry["pending_currency"] = remaining[0]
                carry["ledgers"] = ledgers
                interrupt["asked_count"] = asked + 1
                interrupt["preliminary_data"] = carry
                return interrupt
        else:
            currencies = sorted({e.currency for e in normalized.entries if e.currency})
            ledgers, ask = _resolve_statement_ledgers(db, state.get("user_id"), currencies, lang)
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
                           fx_suggestions, fx_already, lang)
    actionable = bool(match.missing or match.mismatches or match.enrichment or fx_suggestions)
    if not actionable:
        return {"reply": report, "intent": "parse_statement"}

    payload = _serialize_payload(normalized, match, accounts_by_currency, primary, lang)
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
            "detail": tr(
                lang, "st.fx_detail",
                date=date,
                from_amount=s["from_amount"], from_cur=s["from_currency"],
                from_merchant=s["from_merchant"] or tr(lang, "st.fx_expense_default"),
                to_amount=s["to_amount"], to_cur=s["to_currency"],
                to_merchant=s["to_merchant"] or "DEPOSIT",
                from_account=s["from_account"], to_account=s["to_account"]),
        })
    payload["fixes"].extend(fx_fixes)
    return {
        "intent": "parse_statement",
        "asked_count": asked + 1,
        "preliminary_data": payload,
        "pending_interrupt_reason": report,
        "interrupt_payload": {"options": [
            {"label": tr(lang, "rc.opt_all_label"), "value": "全部补记"},
            {"label": tr(lang, "rc.opt_ignore_label"), "value": "忽略"},
        ]},
    }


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


async def _execute_actions(state: dict, payload: dict) -> dict:
    uid = state.get("user_id")
    asked = state.get("asked_count", 0)
    lang = lang_of(state)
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

    mixed = _mixed_ignore_interrupt(parsed, asked, payload, lang)
    if mixed:
        return mixed
    if parsed["ignore"]:
        return {"reply": tr(lang, "st.ignored_done"), "intent": "parse_statement"}

    if not any((parsed["missing"], parsed["fixes"], parsed["fills"])):
        return _action_round_interrupt(tr(lang, "st.actions_unguided"), asked, payload, [
            {"label": tr(lang, "rc.opt_all_label"), "value": "全部补记"},
            {"label": tr(lang, "rc.opt_ignore_label"), "value": "忽略"},
        ])

    # validate references before executing anything
    for key, verb in parsed["fixes"].items():
        if key not in fixes:
            errors.append(tr(lang, "rc.no_such_item", key=key))
            continue
        if not verb:   # bare letter → suggested verb for the kind
            verb = {"duplicate": "删", "fx_transfer": "转"}.get(fixes[key]["kind"], "改")
            parsed["fixes"][key] = verb
        if fixes[key]["kind"] == "fx_transfer" and verb != "转":
            errors.append(tr(lang, "st.err_fx_needs_transfer", key=key))
        elif fixes[key]["kind"] != "fx_transfer" and verb == "转":
            errors.append(tr(lang, "st.err_transfer_only_fx", key=key))
        elif verb == "删" and fixes[key]["kind"] != "duplicate":
            errors.append(tr(lang, "rc.err_delete_dup_only", key=key))
        elif verb == "改" and fixes[key]["kind"] == "duplicate":
            errors.append(tr(lang, "rc.err_dup_needs_delete", key=key))
    _validate_fill_keys(parsed, fills, errors, lang)
    if parsed["missing"] and not ledger_id:
        return {"reply": tr(lang, "st.no_ledger_for_record"), "intent": "parse_statement"}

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
                    errors.append(tr(lang, "st.err_rate_missing", idx=idx))
                    continue
                recorded.append(f"#{tx.id} {missing[idx - 1].get('merchant') or ''}")
                done_missing.add(idx)
            if recorded:
                lines.append(tr(lang, "st.recorded_missing", n=len(recorded),
                                list=LIST_SEP[lang].join(recorded)))
        except Exception as e:
            db.rollback()
            errors.append(tr(lang, "rc.batch_failed", error=e))
        finally:
            db.close()

    _run_fix_actions(parsed, fixes, uid, lines, errors, done_fixes,
                     fx_recorder=_record_fx_transfer, fx_ledger_for=_ledger_for, lang=lang)
    _run_fill_actions(parsed, fills, uid, lines, errors, done_fills, lang)

    if errors:
        err_sep = SEP[lang]
        lines.append(tr(lang, "rc.errors_prefix") + err_sep.join(errors))

    remaining_missing, remaining_fixes, remaining_fills = _remaining_items(
        payload, done_missing, done_fixes, done_fills)
    remaining = bool(remaining_missing or remaining_fixes or remaining_fills)

    reply = "\n".join(lines)
    if not remaining:
        return {"reply": reply + tr(lang, "st.round_done"), "intent": "parse_statement"}

    parts = _remaining_parts(remaining_missing, remaining_fixes, remaining_fills,
                             numbered=True, lang=lang)
    part_sep = SEP[lang]
    reply += tr(lang, "rc.remain_prefix") + part_sep.join(parts) + tr(lang, "rc.remain_continue")
    return _action_round_interrupt(reply, asked, {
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
    }, [
        {"label": tr(lang, "rc.opt_all_label"), "value": "全部补记"},
        {"label": tr(lang, "rc.opt_ignore_label"), "value": "忽略"},
    ])
