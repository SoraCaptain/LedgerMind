"""Receipt (image) node — OCR → VLM → LLM field extraction → HITL clarify → record."""

import json
import os
import re
from datetime import datetime, timedelta
from decimal import Decimal

import structlog

from app.agent.graphs.prompts import RECEIPT_EXTRACTION_PROMPT
from app.agent.i18n import LIST_SEP, lang_of, tr
from app.agent.graphs.resolvers import (
    _account_clarify_text,
    _resolve_account,
    _resolve_category,
)
from app.agent.graphs.utils import _parse_txn_date, _safe_json, merge_resume_fields
from app.agent.local_models import get_text_llm
from app.agent.state import LedgerGraphState
from app.agent.tools.transactions_tools import RateFetchError, _compute_base, _get_session
from app.agent.tools.vision_tools import ocr_image_tool, vlm_understand_image_tool
from app.models.account import Account, AccountType
from app.models.transaction import Transaction
from app.schemas.transaction import normalize_txn_date
from app.services import attachment_storage

logger = structlog.get_logger()

# Receipt payment-method labels that mean "paid in cash", NOT the account
# named 现金 — a JPY receipt saying cash should book to the user's JPY cash
# account (e.g. 「日元」), not the literal-HKD 「现金」 account.
_GENERIC_CASH_LABELS = {"现金", "現金", "CASH"}


# Lines-vs-total noise below this (JPY integer rounding, cent dust) is not
# a dropped-discount signal.
_LINE_SUM_TOLERANCE = 1

# Tax labels receipts print (消費税/税額/GST…); the bare 税/稅 chars also
# appear inside compounds (税抜/税率) — safe, the amount must match too.
_TAX_KEYWORD_RE = re.compile(r"税|稅|GST|VAT|TAX")


def _ocr_prints_tax(ocr_text: str, tax: float) -> bool:
    """True when the receipt itself prints a tax line with this amount.

    An undershoot can mean dropped tax OR missed product lines — only fold
    the residual back as tax when the receipt shows a tax label next to that
    exact amount. Rate digits (税率 8%) don't count: %-suffixed numbers are
    excluded.
    """
    if not ocr_text:
        return False
    text = ocr_text.replace(",", "").replace(",", "")
    for kw in _TAX_KEYWORD_RE.finditer(text):
        window = text[max(0, kw.start() - 20): kw.end() + 30]
        for num in re.finditer(r"\d+(?:\.\d+)?(?!\s*[%％])", window):
            if abs(float(num.group()) - tax) < 0.01:
                return True
    return False


def _reconcile_item_lines(fields: dict) -> None:
    """Keep item_lines summing to amount.

    Discount-heavy receipts (coupons, まとめ値引き…) print reductions as
    standalone negative lines, which extraction tends to drop — leaving
    sum(lines) > amount (regression: Don Quijote ¥19,457 recorded with lines
    summing ¥20,680). Fold the overshoot back as a 折扣 line. The reverse
    (lines < amount) is most often the dropped tax line (regression: 7-11
    ¥1,959 recorded with pre-tax lines summing ¥1,814) — fold it back as a
    消费税 line, but only when the receipt itself prints a tax of that
    amount; otherwise it may be missed items: never fabricate, just warn.
    """
    try:
        amount = float(fields.get("amount") or 0)
    except (TypeError, ValueError):
        return
    lines = fields.get("item_lines") or []
    if amount <= 0 or not lines:
        return
    try:
        lines_total = sum(float(line.get("total") or 0) for line in lines)
    except (TypeError, ValueError):
        return  # unparseable line totals — leave untouched rather than corrupt
    diff = round(lines_total - amount, 2)
    if diff > _LINE_SUM_TOLERANCE:
        fields["item_lines"] = [*lines, {"name": "折扣", "total": -diff}]
    elif diff < -_LINE_SUM_TOLERANCE:
        tax = round(amount - lines_total, 2)
        if _ocr_prints_tax(fields.get("ocr_text") or "", tax):
            fields["item_lines"] = [*lines, {"name": "消费税", "total": tax}]
        else:
            logger.warning(
                "receipt_lines_undershoot_total", amount=amount,
                lines_total=lines_total, lines=len(lines),
            )


def _fields_complete(fields: dict) -> bool:
    """Enough to record WITHOUT a clarify round: a positive amount. The
    account, when the receipt doesn't name a usable one, falls back to the
    default (most-recently-used) account — 默认就是记账，只有金额缺失才追问。"""
    try:
        return float(fields.get("amount") or 0) > 0
    except (TypeError, ValueError):
        return False


def _record_receipt_txn(fields: dict, state: dict, ledger_id, ledger_currency: str) -> dict:
    """Record the transaction from extracted receipt fields (best-effort
    image bind). Shared by the direct path (complete fields) and the
    after-clarify path."""
    lang = lang_of(state)
    db = _get_session()
    try:
        amount = fields.get("amount")
        cur = (fields.get("currency") or ledger_currency).upper()
        amt = Decimal(str(amount))
        tx_type = fields.get("type", "expense")

        # Resolve the payment account (scoped to the user). The receipt's
        # payment method books DIRECTLY only on an EXACT match — the account
        # name resolves AND its currency equals the receipt currency.
        # Anything less (generic cash label, currency mismatch, unresolved
        # name, nothing recognized) asks the human to confirm, offering a
        # best-guess suggestion (currency-matched cash / named candidate /
        # most-recently-used).
        acc_name = (fields.get("account") or "").strip()
        receipt_uid = state.get("user_id")
        account = None       # exact match → record without asking
        suggestion = None    # best guess highlighted in the confirmation ask

        if fields.get("account_confirmed"):
            # the USER answered the ask with this account — their word is the
            # final choice; skips the generic-cash label and currency checks
            # entirely (「现金」 answered by the user is the 现金 account,
            # not a payment-method label)
            account = _resolve_account(db, acc_name, receipt_uid)[0] if acc_name else None

        if account is None and receipt_uid:
            if acc_name and acc_name.upper() in _GENERIC_CASH_LABELS:
                # payment METHOD, not the account named 现金: suggest the
                # cash account in the receipt's own currency
                cashes = (
                    db.query(Account)
                    .filter(
                        Account.user_id == receipt_uid,
                        Account.type == AccountType.cash,
                        Account.default_currency == cur,
                        Account.off_book.is_(False),
                    )
                    .all()
                )
                suggestion = next((a for a in cashes if a.name == "现金"), None) or (cashes[0] if cashes else None)
            elif acc_name:
                cand = _resolve_account(db, acc_name, receipt_uid)[0]
                if cand is not None:
                    if (cand.default_currency or "").upper() == cur or fields.get("account_confirmed"):
                        # exact match — or the USER explicitly answered with
                        # this account in the clarify round, which outranks the
                        # receipt's own label (and its currency check)
                        account = cand
                    else:
                        suggestion = cand  # name matched, currency differs
            if account is None and suggestion is None:
                last = (
                    db.query(Transaction)
                    .join(Account, Transaction.account_id == Account.id)
                    .filter(Transaction.user_id == receipt_uid, Account.off_book.is_(False))
                    .order_by(Transaction.id.desc())
                    .first()
                )
                suggestion = db.get(Account, last.account_id) if last else None

        if account is None:
            # 反问确认记账账户 — the question always has real content
            accounts = (
                db.query(Account)
                .filter(Account.user_id == receipt_uid, Account.off_book.is_(False))
                .order_by(Account.id)
                .limit(12)
                .all()
                if receipt_uid else []
            )
            if not accounts:
                return {
                    "pending_interrupt_reason": tr(lang, "rcpt.no_accounts"),
                    "intent": "parse_receipt",
                    "preliminary_data": fields,
                    "asked_count": 1,
                }
            reason = (tr(lang, "rcpt.reason_mismatch", name=acc_name, cur=cur)
                      if acc_name else tr(lang, "rcpt.reason_no_method"))
            sugg_line = (tr(lang, "rcpt.suggestion_line", name=suggestion.name,
                            cur=suggestion.default_currency)
                         if suggestion else "")
            acc_line = LIST_SEP[lang].join(f"{a.name}({a.default_currency})" for a in accounts)
            return {
                "pending_interrupt_reason": (
                    tr(lang, "rcpt.ask_account", amount=amt, cur=cur, reason=reason)
                    + sugg_line
                    + tr(lang, "rcpt.accounts_avail", list=acc_line)
                ),
                "intent": "parse_receipt",
                "preliminary_data": fields,
                "asked_count": 1,
            }

        # Find category (scoped to the user — never match another user's category)
        cat_name = fields.get("category", "其它")
        cat = _resolve_category(db, cat_name, receipt_uid)

        # Actual occurrence time from the receipt. The prompt extracts
        # "YYYY-MM-DD[ HH:MM]" in the receipt's LOCAL time — convert to the
        # naive-UTC convention when a time is present, using the client's
        # tz_offset (JS getTimezoneOffset: UTC+9 → -540). Parsed BEFORE the
        # conversion so a receipt photographed days later converts at the
        # purchase day's rate, not today's.
        raw_dt = _parse_txn_date(fields.get("date"))
        if raw_dt is not None and (raw_dt.hour, raw_dt.minute) != (0, 0):
            tz = state.get("tz_offset")
            if isinstance(tz, (int, float)):
                raw_dt = raw_dt + timedelta(minutes=tz)
        txn_dt = normalize_txn_date(raw_dt)
        on_date = (
            txn_dt.date().isoformat()
            if txn_dt is not None and txn_dt.date() < datetime.utcnow().date()
            else None
        )

        try:
            computed_rate, base_amount = _compute_base(amt, cur, ledger_currency, None, on_date)
        except RateFetchError as exc:
            # receipt flow has no rate input channel — "provide a rate" from
            # the shared message would be a dead end here
            return {"reply": tr(lang, "rcpt.rate_failed",
                                from_cur=exc.currency, to_cur=exc.ledger_currency),
                    "intent": "parse_receipt"}

        tx = Transaction(
            type=tx_type, ledger_id=ledger_id, category_id=cat.id if cat else None,
            user_id=state.get("user_id"),
            account_id=account.id, original_amount=amt, currency=cur,
            exchange_rate=computed_rate, base_amount=base_amount, base_currency=ledger_currency,
            title=fields.get("title"), merchant=fields.get("merchant"), notes=fields.get("notes"),
            item_lines=fields.get("item_lines") or [],
            txn_date=txn_dt,
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)

        # Bind the receipt image to the recorded txn (best-effort) — shows up
        # in the txn's edit-dialog image strip via the attachment endpoints.
        if attachment_storage.bind_image_to_txn(db, tx.id, state.get("user_id"), state.get("image_path")):
            logger.info("receipt_image_bound", tx_id=tx.id)

        item_count = len(fields.get("item_lines") or []) or 0
        reply = tr(lang, "rcpt.recorded",
                   category=cat.name if cat else tr(lang, "rcpt.uncategorized"),
                   amount=amt, cur=cur)
        if item_count:
            reply += tr(lang, "rcpt.items_note", n=item_count)
        reply += tr(lang, "rcpt.merchant_line",
                    merchant=fields.get("merchant") or tr(lang, "rcpt.unknown_merchant"))
        if fields.get("account_confirmed") and (account.default_currency or "").upper() != cur:
            # user-answered account whose currency differs from the receipt
            reply += tr(lang, "rcpt.account_confirmed_line", name=account.name,
                        cur=account.default_currency)
        else:
            reply += tr(lang, "rcpt.account_line", name=account.name, cur=cur)
        if txn_dt is not None and fields.get("date"):
            # show in the receipt's printed (local) form: UTC storage + offset back
            local_dt = txn_dt - timedelta(minutes=state.get("tz_offset") or 0)
            reply += tr(lang, "rcpt.time_line", dt=local_dt.strftime("%Y-%m-%d %H:%M"))
        reply += f"\n#ID{tx.id}"
        return {"reply": reply, "intent": "parse_receipt"}
    except Exception as e:
        db.rollback()
        return {"reply": tr(lang, "rcpt.record_failed", error=e)}
    finally:
        db.close()


def _build_receipt_clarify(fields: dict, ledger_currency: str,
                           lang: str = "zh") -> str:
    """Build a clarification message for receipt extraction results."""
    parts = []
    amount = fields.get("amount")
    currency = fields.get("currency", ledger_currency)
    merchant = fields.get("merchant")
    items = fields.get("item_lines") or []
    account = fields.get("account")
    category = fields.get("category")

    parts.append(tr(lang, "rcpt.clarify_header"))
    if merchant:
        parts.append(tr(lang, "rcpt.clarify_merchant", merchant=merchant))
    if amount and float(amount) > 0:
        parts.append(tr(lang, "rcpt.clarify_amount", amount=amount, currency=currency))
    if items:
        parts.append(tr(lang, "rcpt.clarify_items"))
        for item in items[:8]:  # max 8 items
            name = item.get("name", "?")
            total = item.get("total", "")
            parts.append(f"   · {name}{' ' + str(total) + ' ' + currency if total else ''}")
    if account:
        parts.append(tr(lang, "rcpt.clarify_account", account=account))
    if category:
        parts.append(tr(lang, "rcpt.clarify_category", category=category))

    # Highlight missing fields
    missing = []
    if not amount or float(amount) <= 0:
        missing.append(tr(lang, "rcpt.m_amount"))
    if not account:
        missing.append(tr(lang, "rcpt.m_account"))

    if missing:
        parts.append("")
        parts.append(tr(lang, "rcpt.clarify_missing",
                        fields=", ".join(missing)))
        parts.append(tr(lang, "rcpt.clarify_hint"))

    return "\n".join(parts)


async def parse_receipt_node(state: LedgerGraphState) -> dict:
    """Parse a receipt image: OCR → extract fields → clarify/record."""

    image_path = state.get("image_path")
    ledger_currency = state.get("current_ledger_currency", "HKD")
    ledger_id = state.get("current_ledger_id")
    lang = lang_of(state)

    if not image_path or not os.path.isfile(image_path):
        return {"reply": tr(lang, "rcpt.ask_image")}

    asked = state.get("asked_count", 0)

    # Step 1: OCR
    if asked == 0:
        ocr_resp = json.loads(ocr_image_tool.invoke({"image_path": image_path}))
        ocr_text = ocr_resp.get("text", "")

        if not ocr_text or len(ocr_text.strip()) < 3:
            # OCR failed or too little text — try VLM
            vlm_resp = json.loads(vlm_understand_image_tool.invoke({
                "image_path": image_path,
                "question": "请详细描述这张小票或账单图片中的所有文字和数字，包括商家名称、日期、每项商品名称和价格、总金额、付款方式。"
            }))
            ocr_text = vlm_resp.get("text", "")

        if not ocr_text or len(ocr_text.strip()) < 3:
            return {"reply": tr(lang, "rcpt.ocr_failed")}

        # Step 2: LLM extracts structured fields
        llm = get_text_llm(temperature=0.0)
        # The user's text sent ALONGSIDE the image is supplementary input
        # (「日元旅游」= the account to book, 「午餐」= title/category…) — fold
        # it into the extraction as a hint. Explicit user-provided info wins
        # over OCR inference; amount/date default to the receipt unless the
        # user explicitly stated them.
        user_note = (state.get("text") or "").strip()
        note_block = ""
        if user_note:
            note_block = (
                f"\n\n用户随图附言：{user_note}\n"
                "（附言是用户主动写的，优先于OCR推断——附言指明的账户/分类/标题/币种应采纳；"
                "金额与日期以小票为准，除非附言里明确写了金额。）"
            )
        # single USER message — the vLLM chat template rejects system-only
        # payloads ("No user query found in messages")
        resp = await llm.ainvoke([
            {"role": "user", "content": RECEIPT_EXTRACTION_PROMPT.format(
                ledger_currency=ledger_currency,
                ocr_text=ocr_text[:4000],  # truncate if very long
            ) + note_block}
        ])
        fields = _safe_json(resp.content)
        # extraction JSON often carries explicit nulls — a PRESENT-but-null
        # item_lines defeats every .get(..., []) default downstream (len(None)
        # crashed the record); normalize to [] at the source
        if fields.get("item_lines") is None:
            fields["item_lines"] = []
        fields["ocr_text"] = ocr_text  # keep for reference

        # Deterministic note-as-account: when the accompanying text resolves
        # to one of the user's accounts, it IS the intended payer — the user
        # typed it, so it overrides the receipt's payment-method label (the
        # LLM tends to keep the OCR label despite the prompt hint).
        if user_note:
            db = _get_session()
            try:
                hinted, _reason = _resolve_account(db, user_note, state.get("user_id"))
                if hinted is None:
                    # The strict resolver drops near-ties (「日元旅游」 matches
                    # 日本旅游 0.75 AND 日元 0.67 → not_found). The user typed
                    # the note deliberately: take the BEST similar match.
                    from app.agent.graphs.resolvers import _SIMILAR_THRESHOLD, _rank_similar
                    accs = db.query(Account).filter(
                        Account.user_id == state.get("user_id")
                    ).all()
                    best = _rank_similar(user_note, [a.name for a in accs], _SIMILAR_THRESHOLD, limit=1)
                    if best:
                        hinted = next(a for a in accs if a.name == best[0][0])
            finally:
                db.close()
            if hinted is not None:
                fields["account"] = hinted.name
            else:
                # explicit amount in the note wins over the receipt (user
                # typed it — e.g. correcting an unreadable total). Require a
                # money-looking number: ≥2 digits or decimals, so quantities
                # like 「3号色」 don't hijack the amount.
                m = re.search(r"\d+(?:\.\d+)?", user_note.replace(",", ""))
                if m and (len(m.group().split(".")[0]) >= 2 or "." in m.group()):
                    fields["amount"] = Decimal(m.group())

        # Fold dropped discount lines back in AFTER the amount is final
        # (receipt total, or a user-note amount override above).
        _reconcile_item_lines(fields)

        # Check if OCR was too vague
        if not fields.get("amount") or float(fields.get("amount", 0)) <= 0:
            # Try VLM to see if it can find the amount
            vlm_resp = json.loads(vlm_understand_image_tool.invoke({
                "image_path": image_path,
                "question": "这张图片中的总金额是多少？（只回答数字和货币，如 145.00 HKD）"
            }))
            vlm_text = vlm_resp.get("text", "")
            if vlm_text:
                # Try to extract amount + currency from VLM answer
                fields["vlm_amount_hint"] = vlm_text

        # Complete fields (amount + account from the receipt itself) — record
        # NOW. Hanging on a clarify round here used to strand the flow: with
        # nothing missing the "question" was empty and nothing ever recorded.
        if _fields_complete(fields):
            return _record_receipt_txn(fields, state, ledger_id, ledger_currency)

        return {
            "intent": "parse_receipt",
            "preliminary_data": fields,
            "asked_count": 1,
            "pending_interrupt_reason": _build_receipt_clarify(fields, ledger_currency, lang),
        }

    # Step 3: User responded to clarify questions — parse their answer.
    # On resume the classifier re-runs and OVERWRITES preliminary_data with
    # its own (often emptier) extraction; hitl_data holds the fields saved at
    # interrupt time. Old fields are the base; the fresh extraction only
    # overrides with NON-EMPTY values (its template emits explicit nulls).
    data = merge_resume_fields(state)
    user_answer = state.get("text", "").strip()

    # Try to update fields based on user answer
    # The user might provide missing info like "金额是 145 HKD" or "支付宝"
    update_prompt = f"""用户对系统关于小票识别的追问给出了回答。请把用户回答中提供的信息更新到原有字段中。

原字段: {json.dumps(data, ensure_ascii=False, default=str)}
用户回答: {user_answer}

输出更新后的完整JSON（保留原先已有的字段，只补充/修正用户新给的信息）："""
    llm = get_text_llm(temperature=0.0)
    resp = await llm.ainvoke([{"role": "user", "content": update_prompt}])
    fields = _safe_json(resp.content)
    if not fields:
        fields = data  # keep original if parsing fails

    # An account the USER typed in reply to our ask is their FINAL choice —
    # book it there regardless of currency. The exact-match-including-currency
    # confirm exists for RECEIPT-derived payment labels; without this, a
    # currency-mismatched answer (小票 JPY, 账户 汇丰Red HKD) re-asked the
    # same question forever.
    if user_answer:
        db = _get_session()
        try:
            answered = _resolve_account(db, user_answer, state.get("user_id"))[0]
        finally:
            db.close()
        if answered is not None:
            fields["account"] = answered.name
            fields["account_confirmed"] = True

    # Step 4: Check completeness
    amount = fields.get("amount")
    if not amount or float(amount) <= 0:
        return {
            "intent": "parse_receipt",
            "preliminary_data": fields,
            "asked_count": asked + 1,
            "pending_interrupt_reason": tr(lang, "rcpt.ask_amount"),
        }

    # Step 5: Record the transaction. The LLM field rewrite above can drift
    # (drop the folded 折扣/消费税 line again); ocr_text doesn't survive the
    # rewrite, so carry it over for the reconcile.
    fields.setdefault("ocr_text", data.get("ocr_text"))
    _reconcile_item_lines(fields)
    return _record_receipt_txn(fields, state, ledger_id, ledger_currency)
