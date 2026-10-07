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
from datetime import datetime, time
from decimal import Decimal

import structlog

from app.agent.config import settings as agent_settings
from app.agent.graphs.prompts import STATEMENT_EXTRACTION_PROMPT
from app.agent.graphs.resolvers import _resolve_account, _resolve_category
from app.agent.graphs.utils import _safe_json, merge_resume_fields
from app.agent.local_models import get_text_llm
from app.agent.tools.transactions_tools import (
    _compute_base,
    _get_session,
    delete_transaction,
    update_transaction,
)
from app.agent.tools.vision_tools import _ocr_via_vllm
from app.models.account import Account
from app.models.transaction import Transaction
from app.routers.upload import UPLOAD_DIR
from app.schemas.transaction import normalize_txn_date
from app.services.pdf_extract import extract_pdf_text
from app.services.reconciliation import (
    MatchResult,
    NormalizedStatement,
    match_statement,
    normalize_statement_entries,
)

logger = structlog.get_logger()

# long statements: cap the transcription fed to the extraction LLM
_MAX_LLM_CHARS = 12000

_LABELS_CN = {
    "boundary": "边界过账，可能属上/本期",
    "next_statement": "可能延至下期入账",
    "unmatched": "记错账户/日期的候选线索",
}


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


def _entry_line(entry) -> str:
    date = entry.date.isoformat() if entry.date else "?"
    return f"{date} {entry.merchant or '未知商户'} {entry.amount} {entry.currency or '?'}"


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
    normalized: NormalizedStatement, match: MatchResult, account: Account
) -> dict:
    """Everything the 5b action round needs, kept in pending (in-memory)."""
    fixes = []
    fills = []
    keys = _letter_keys(len(match.mismatches) + len(match.enrichment))
    for key, m in zip(keys, match.mismatches):
        fixes.append({
            "key": key, "kind": m.kind, "txn_id": m.txn.id,
            "fix": m.fix, "detail": m.detail,
        })
    for key, c in zip(keys[len(match.mismatches):], match.enrichment):
        fills.append({
            "key": key, "txn_id": c.txn.id,
            "mode": c.mode, "merchant": c.merchant,
        })
    return {
        "stage": "actions",
        "account_id": account.id,
        "account_name": account.name,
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
    normalized: NormalizedStatement, match: MatchResult, account: Account,
    pages_truncated: bool, text_truncated: bool = False,
) -> str:
    head = f"🔍 月结单对账（{account.name}"
    if normalized.bank:
        head += f" · {normalized.bank}"
    if normalized.card_last4:
        head += f" •{normalized.card_last4}"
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

    total = len(match.matched) + len(match.missing) + len(match.mismatches) + len(match.uncertain)
    lines.append(f"✅ 已记录 {len(match.matched)} 笔" + (f"（共核对 {total} 笔）" if total else ""))

    payload = _serialize_payload(normalized, match, account)
    if payload["fixes"]:
        lines.append(f"✏️ 疑似记错 {len(payload['fixes'])} 笔：")
        for f in payload["fixes"]:
            verb = "删" if f["kind"] == "duplicate" else "改"
            lines.append(f"  {f['key']}. {f['detail']} → 「{verb}{f['key']}」")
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

    # the action round executes against the parked payload — no file needed
    if stage == "actions":
        return await _execute_actions(state, data)

    file_path = state.get("file_path")
    if not file_path:
        return {"reply": "请发送银行/信用卡的月结单 PDF 文件，我来帮你对账。", "intent": "parse_statement"}

    real = _validate_upload_path(file_path)
    if real is None:
        return {"reply": "收到的文件无效，请通过聊天窗口重新上传 PDF。", "intent": "parse_statement"}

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

        llm = get_text_llm(temperature=0.0)
        note_text = user_note if stage != "password" else ""  # the password is never a hint
        note_block = f"\n\n用户随文件附言：{note_text}\n（附言可能是对账账户提示，供 statement_meta.bank 参考）\n" if note_text else ""
        resp = await llm.ainvoke([
            {"role": "user", "content": STATEMENT_EXTRACTION_PROMPT + note_block + "\n\nPDF文本：\n" + result.text[:_MAX_LLM_CHARS]}
        ])
        extraction = _safe_json(resp.content)
        if not extraction:
            return {"reply": "无法解析这份月结单的内容，请重试或换一份。", "intent": "parse_statement"}

    normalized = normalize_statement_entries(
        extraction, max_entries=agent_settings.reconcile_max_entries
    )
    if not normalized.entries and not normalized.excluded:
        return {"reply": "这份 PDF 只有组合摘要、没有交易明细。请下载含「Transaction History / 交易明细」的完整月结单再试。", "intent": "parse_statement"}

    # ── account resolution: note hint > bank name; ask when unresolved ──
    db = _get_session()
    try:
        account = None
        if stage == "account":
            account = _resolve_account(db, user_note, state.get("user_id"))[0]
            if account is None:
                # runtime bumps asked_count again on each save — threshold 3
                # leaves two real attempts before giving up
                if asked >= 3:
                    return {"reply": "还是没能对上账户，请先「新建账户」后再重新上传月结单。", "intent": "parse_statement"}
                return _ask_account(state, normalized, extraction, password, asked, pages_truncated, text_truncated)
        else:
            probes = [n for n in (
                # the password round's text is the password, not an account name
                user_note if stage != "password" else None,
                normalized.bank,
                f"{normalized.bank} {normalized.card_last4}" if normalized.bank else None,
            ) if n]
            for probe in probes:
                account = _resolve_account(db, probe, state.get("user_id"))[0]
                if account is not None:
                    break
        if account is None:
            return _ask_account(state, normalized, extraction, password, asked, pages_truncated, text_truncated)

        match = match_statement(
            db, state.get("user_id"), normalized, account.id,
            date_buffer_days=agent_settings.reconcile_date_buffer_days,
            post_date_buffer_days=agent_settings.reconcile_post_date_buffer_days,
            merchant_threshold=agent_settings.merchant_fuzzy_threshold,
        )
    finally:
        db.close()

    report = _build_report(normalized, match, account, pages_truncated, text_truncated)
    actionable = bool(match.missing or match.mismatches or match.enrichment)
    if not actionable:
        return {"reply": report, "intent": "parse_statement"}

    payload = _serialize_payload(normalized, match, account)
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


def _ask_account(
    state: dict, normalized: NormalizedStatement, extraction: dict,
    password: str | None, asked: int,
    pages_truncated: bool = False, text_truncated: bool = False,
) -> dict:
    db = _get_session()
    try:
        accounts = (
            db.query(Account)
            .filter(Account.user_id == state.get("user_id"), Account.off_book.is_(False))
            .order_by(Account.id)
            .limit(12)
            .all()
        )
    finally:
        db.close()
    if not accounts:
        return {"reply": "你还没有账户，先创建一个再对账，例如「新建账户 汇丰Red HKD」。", "intent": "parse_statement"}

    cur = next((e.currency for e in normalized.entries if e.currency), None)
    warn = ""
    if cur:
        mismatches = [a for a in accounts if (a.default_currency or "").upper() != cur]
        if len(mismatches) == len(accounts):
            warn = f"\n注意：账单货币是 {cur}，你的账户货币都不同（双币卡可忽略）。"
    names = "、".join(a.name for a in accounts)
    return {
        "intent": "parse_statement",
        "asked_count": asked + 1,
        "preliminary_data": {
            "stage": "account", "extraction": extraction, "password": password,
            "pages_truncated": pages_truncated, "text_truncated": text_truncated,
        },
        "pending_interrupt_reason": f"这份月结单（{normalized.bank or '未知银行'}）是哪个账户的？\n可用账户：{names}{warn}\n回复账户名即可。",
        "interrupt_payload": {"options": [
            {"label": a.name, "value": a.name} for a in accounts[:6]
        ]},
    }


# ═════════════════════════ action round (step 5b) ═══════════════════════════

_ACTION_NUM = re.compile(r"^(\d+)(?:-(\d+))?$")
_ACTION_FIX = re.compile(r"^([改删])([A-Z]+)$")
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
            fixes[m.group(2)] = m.group(1)
        elif m := _ACTION_FILL.match(tok):
            fills.add(m.group(1))
        else:
            bad.append(tok)
    return {"missing": missing, "fixes": fixes, "fills": fills, "ignore": ignore, "bad": bad}


def _record_missing(db, item: dict, uid: int, ledger_id, account_id, ledger_currency: str):
    """Insert one confirmed missing entry via the standard recording shape."""
    cat = _resolve_category(db, "其它", uid)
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
        type=item["type"], ledger_id=ledger_id, category_id=cat.id if cat else None,
        user_id=uid, account_id=account_id,
        original_amount=amt, currency=cur,
        exchange_rate=rate, base_amount=base, base_currency=ledger_currency,
        title=(item.get("merchant") or "账单补记")[:120],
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
        args["txn_date"] = fix["txn_date"].isoformat()
    r = update_transaction.invoke(args)
    return _tool_ok(r), r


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
        elif verb == "删" and fixes[key]["kind"] != "duplicate":
            errors.append(f"「删」只用于重复记录，{key} 请用「改{key}」")
        elif verb == "改" and fixes[key]["kind"] == "duplicate":
            errors.append(f"{key} 是重复记录，请用「删{key}」")
    for key in parsed["fills"]:
        if key not in fills:
            errors.append(f"没有 {key} 这一项")
    if parsed["missing"] and not ledger_id:
        return {"reply": "找不到当前账本，无法补记。请先切换到目标账本再回复。", "intent": "parse_statement"}

    if parsed["missing"]:
        db = _get_session()
        try:
            recorded = []
            for idx in sorted(parsed["missing"]):
                tx = _record_missing(
                    db, missing[idx - 1], uid, ledger_id,
                    payload.get("account_id"), ledger_currency,
                )
                recorded.append(f"#{tx.id} {missing[idx - 1].get('merchant') or ''}")
                done_missing.add(idx)
            lines.append(f"✅ 已补记 {len(recorded)} 笔（分类默认「其它」，可稍后修改）：" + "、".join(recorded))
        except Exception as e:
            db.rollback()
            errors.append(f"补记失败: {e}")
        finally:
            db.close()

    for key, verb in parsed["fixes"].items():
        item = fixes.get(key)
        if item is None or (verb == "删") != (item["kind"] == "duplicate"):
            continue  # already reported above
        fix = dict(item["fix"])
        fix["txn_id"] = item["txn_id"]
        ok, detail = _apply_fix(fix, uid)
        if ok:
            done_fixes.add(key)
            verb_cn = "已删除" if item["kind"] == "duplicate" else "已修正"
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
