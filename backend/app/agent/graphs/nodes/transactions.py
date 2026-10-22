"""Transaction handler nodes — record (with HITL + currency-mismatch flow), query, update/delete.

The record intent's HITL sub-flows (currency mismatch, transfer sides,
refund resolve/confirm) live in txn_flows.py and are driven from here."""

import json
from datetime import datetime, timedelta
from decimal import Decimal

from fastapi import HTTPException

from app.agent.graphs.resolvers import (
    _account_clarify_text,
    _resolve_account,
    _resolve_category,
)
from app.agent.i18n import LIST_SEP, lang_of, tr
from app.agent.graphs.utils import _parse_txn_date, merge_resume_fields
from app.agent.graphs.nodes.txn_flows import (
    _SIDE_FLOW_MARKERS,
    _currency_mismatch_flow,
    _currency_stated,
    _proxy_close_flow,
    _proxy_prepare,
    _refund_prepare,
    _transfer_sides_flow,
    _user_ledgers,
)
from app.agent.observability import observe_query
from app.agent.state import LedgerGraphState
from app.agent.tools.analysis_tools import find_duplicates_tool
from app.agent.tools.transactions_tools import (
    RateFetchError,
    _compute_base,
    _get_session,
    _parse_to_amount,
    delete_transaction,
    query_transactions as qt,
    update_transaction,
)
from app.core.config import settings
from app.services.refunds import (
    check_refund_cap,
    refund_legs,
    refunded_base_total,
    resolve_refund_original,
)
from app.services.proxy import (
    ensure_proxy_income_category,
    proxy_repayment_totals,
    resolve_proxy_original,
)
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.schemas.transaction import normalize_txn_date
from app.services import attachment_storage
from app.services.suggestions import (
    strong_suggestion,
    suggest_category,
    top_account_options,
)


def _dup_warning(tx: Transaction, uid, lang: str = "zh") -> str:
    """Double-send warning for a just-recorded txn. The record has already
    succeeded — a check failure must stay silent, never eat the reply."""
    try:
        r = json.loads(find_duplicates_tool.invoke({"tx_id": tx.id, "user_id": uid}))
        dups = r.get("duplicates") or []
        if dups:
            return tr(lang, "txn.dup_warning", tx_id=dups[0]["tx_id"])
    except Exception:
        return ""
    return ""


def _account_options(state: LedgerGraphState, data: dict) -> list[dict]:
    """Top-N account quick options for the missing-account clarify; ranked by
    the user's usage (category-scoped). Failure degrades to no options —
    typing an account name always remains available."""
    db = _get_session()
    try:
        return top_account_options(db, state.get("user_id"), data.get("category"))
    except Exception:
        return []
    finally:
        db.close()


async def record_transaction_node(state: LedgerGraphState) -> dict:
    """Record a transaction. If missing fields or currency mismatch, trigger HITL."""
    lang = lang_of(state)
    data = merge_resume_fields(state)
    # a transfer-side menu round keeps its known amount under side_amount —
    # restore it before the missing-amount check can misfire
    if data.get("user_choice") == "transfer_side" and "side_amount" in data:
        data["amount"] = data.pop("side_amount")
    # A live refund flow owns the pending: a prose answer to the which-expense
    # round re-runs the record extractor, which reads the bare description
    # (商户/日期, no 退款 word) as a NEW expense and flips type back —
    # recording a duplicate expense with the parked amount instead of
    # resuming the refund (prod: #280). While a refund round is being
    # answered type stays refund; an unrelated message drops hitl_data via
    # answers_pending=False and escapes the pin. Proxy repayments pin the
    # same way (the pick round's prose answer reads as income otherwise).
    _pinned_type = (state.get("hitl_data") or {}).get("type")
    if (
        state.get("pending_question")
        and state.get("answers_pending") is not False
        and _pinned_type in ("refund", "proxy_in")
    ):
        data["type"] = _pinned_type
    ledger_currency = state.get("current_ledger_currency", "")

    # ── Missing field check ──
    # side-flow rounds own their amount resolution — a garbage answer there
    # re-asks the SIDE-SPECIFIC question in the transfer block, not this one
    amount = data.get("amount")
    _side_round = (data.get("type") or "expense") == "transfer" and (
        data.get("user_choice") in _SIDE_FLOW_MARKERS
    )
    if (amount is None or float(amount) <= 0) and not _side_round:
        return {
            "pending_interrupt_reason": tr(lang, "txn.ask_amount"),
            "intent": "record_transaction",
            "preliminary_data": data,
        }

    # ── Refund: resolve + confirm the original expense before anything else ──
    # (account is NOT asked upfront for refunds — it defaults to the payer)
    if (data.get("type") or "expense") == "refund":
        early = _refund_prepare(state, data)
        if early is not None:
            return early

    # ── Proxy repayment: resolve + confirm the advance (or run the lump
    # settlement plan) before anything else. Account is not asked upfront —
    # a single repayment defaults to the advance's rail, the settlement
    # flow asks its own rail question. ──
    if (data.get("type") or "expense") == "proxy_in":
        early = _proxy_prepare(state, data)
        if early is not None:
            return early

    # captured before the ledger-default fill; the evidence check keeps a
    # history-inherited currency from counting as user-stated
    raw_currency = (data.get("currency") or "").strip()
    stated_currency = bool(raw_currency) and _currency_stated(
        raw_currency.upper(), state.get("text") or ""
    )
    currency = data.get("currency") or ledger_currency
    data["currency"] = currency.upper()

    account = data.get("account")
    if not account and (data.get("type") or "expense") not in ("refund", "proxy_in"):
        return {
            "pending_interrupt_reason": tr(lang, "txn.ask_account"),
            "interrupt_payload": {"options": _account_options(state, data)},
            "intent": "record_transaction",
            "preliminary_data": data,
        }

    if (data.get("type") or "expense") == "transfer" and not data.get("to_account"):
        return {
            "pending_interrupt_reason": tr(lang, "txn.ask_to_account"),
            "interrupt_payload": {"options": _account_options(state, data)},
            "intent": "record_transaction",
            "preliminary_data": data,
        }

    # ── Currency mismatch check ──
    # A refund in the ORIGINAL's currency carries no independent rate
    # decision: it inherits the original's booking rate, so the booked net
    # equals the fee (no drift between legs) and no menu round is needed.
    # A proxy repayment in the ADVANCE's currency likewise (PROXY §5.2).
    _inherit_rate_of = None
    if (
        (data.get("type") or "expense") == "refund"
        and data.get("refund_target_currency")
        and currency.upper() == str(data["refund_target_currency"]).upper()
    ):
        _inherit_rate_of = "refund_target_rate"
    elif (
        (data.get("type") or "expense") == "proxy_in"
        and data.get("proxy_target_currency")
        and currency.upper() == str(data["proxy_target_currency"]).upper()
    ):
        _inherit_rate_of = "proxy_target_rate"
    if _inherit_rate_of is not None:
        if data.get(_inherit_rate_of) is not None:
            data["exchange_rate"] = data[_inherit_rate_of]
    else:
        mismatch, ledger_currency = _currency_mismatch_flow(state, data, currency, ledger_currency)
        if mismatch is not None:
            return mismatch

    # ── Execute record ──

    db = _get_session()
    try:
        # `or 0`: fill-marker garbage rounds pass through with amount=None —
        # the transfer block re-asks before any record uses it
        amt = Decimal(str(data.get("amount") or 0))
        cur = (data.get("currency") or ledger_currency).upper()
        tx_type = data.get("type", "expense")
        # data["ledger_id"] is set when the currency-mismatch flow switched
        # ledgers — record there instead of the (former) active one
        ledger_id = data.get("ledger_id") or state.get("current_ledger_id")
        if not ledger_id:
            return {"reply": tr(lang, "txn.no_ledger")}
        state_user_id = state.get("user_id")
        # data["ledger_id"] only ever comes from server-side HITL switches, but
        # scope it anyway: a txn must never land in another user's ledger
        ledger = db.get(Ledger, ledger_id)
        if not ledger or ledger.owner_id != state_user_id:
            return {"reply": tr(lang, "txn.ledger_not_found", ledger_id=ledger_id)}

        refund_original = None
        if tx_type == "refund":
            target_id = data.get("refund_target_id")
            if not target_id:
                return {
                    "reply": "退款缺少原支出链接，请重发（如「亚马逊那笔退款 97」或「#12 退款 97」）。",
                    "intent": "record_transaction",
                }
            try:
                refund_original = resolve_refund_original(db, state_user_id, int(target_id), ledger_id)
            except HTTPException as exc:
                return {
                    "reply": f"❌ {exc.detail} 这笔退款没有记录。",
                    "intent": "record_transaction",
                }

        proxy_advance = None
        if tx_type == "proxy_in":
            target_id = data.get("proxy_target_id")
            if not target_id:
                return {
                    "reply": "代购回款缺少垫付链接，请重发（如「奶茶那笔回款 105」或「#12 回款 105」）。",
                    "intent": "record_transaction",
                }
            try:
                proxy_advance = resolve_proxy_original(db, state_user_id, int(target_id), ledger_id)
            except HTTPException as exc:
                return {
                    "reply": f"❌ {exc.detail} 这笔回款没有记录。",
                    "intent": "record_transaction",
                }

        acc_name = data.get("account", "")
        if tx_type == "refund" and not acc_name:
            # money usually returns to the payer — the original's account
            account = refund_original.account
        elif tx_type == "proxy_in" and not acc_name:
            # the repayment usually rides the same rail the advance left on
            account = proxy_advance.account
        else:
            account, acc_reason = _resolve_account(db, acc_name, state_user_id)
            if account is None:
                return {"reply": _account_clarify_text(db, acc_name, state_user_id, acc_reason, lang=lang)}

        to_account = None
        to_amount_val: Decimal | None = None
        to_currency_val: str | None = None
        invalid_to_amount = False
        if tx_type == "transfer":
            to_name = data.get("to_account")
            to_account, to_reason = _resolve_account(db, to_name, state_user_id)
            if to_account is None:
                return {"reply": _account_clarify_text(db, to_name, state_user_id, to_reason, role="转入", lang=lang)}
            if to_account.id == account.id:
                return {"reply": "转出和转入不能是同一个账户，请换一个转入账户。"}
            from_cur = (account.default_currency or settings.BASE_CURRENCY).upper()
            dest_cur = (to_account.default_currency or settings.BASE_CURRENCY).upper()
            # An unstated currency on a transfer means the from-account's own
            # — never the ledger default (the frontend locks it the same way)
            if not stated_currency:
                data["currency"] = cur = from_cur
            sides, amt, cur = _transfer_sides_flow(
                state, data, account, to_account, amt, cur, from_cur, dest_cur, stated_currency,
            )
            if sides is not None:
                return sides
            # The received amount exists only when the destination currency
            # differs; to_currency is derived from the account, never modeled.
            raw_to_amount = data.get("to_amount")
            if raw_to_amount is not None and dest_cur != cur:
                to_amount_val = _parse_to_amount(raw_to_amount)
                if to_amount_val is not None:
                    to_currency_val = dest_cur
                else:
                    invalid_to_amount = True
            if to_amount_val is None and dest_cur != cur:
                # cross-currency snapshot even without a known amount — the
                # to-side display falls back to it, not the txn currency
                to_currency_val = dest_cur

        cat_name = (data.get("category") or "").strip()
        cat = _resolve_category(db, cat_name, state.get("user_id"))
        # never drop an unmatched category silently — the user said WHAT it
        # was; surfacing the miss lets them fix it (edit dialog) or rephrase.
        # Before falling back to 其它, a strong title/merchant history pattern
        # auto-fills the category (disclosed in the reply); weak patterns only
        # re-order the warning's available list
        cat_warning = ""
        if cat is None:
            ranked = []
            if (data.get("type") or "expense") == "expense":
                ranked = suggest_category(
                    db, state.get("user_id"), ledger_id, data.get("title"), data.get("merchant")
                )
            if strong_suggestion(ranked):
                cat = db.get(Category, ranked[0][0])
                why = tr(lang, "txn.cat_miss_prefix", cat_name=cat_name) if cat_name else ""
                cat_warning = tr(lang, "txn.cat_from_history", prefix=why, category=cat.name)
            elif cat_name:
                avail = [name for _id, name, _c in ranked]
                avail += [
                    c.name
                    for c in db.query(Category)
                    .filter(Category.user_id == state.get("user_id"))
                    .order_by(Category.id)
                    .all()
                    if c.name not in avail
                ][:10]
                avail_line = (
                    LIST_SEP[lang].join(avail) if avail else tr(lang, "txn.none_label")
                )
                cat_warning = tr(
                    lang, "txn.cat_fallback",
                    cat_name=cat_name, uncat=tr(lang, "txn.uncategorized"), avail=avail_line,
                )

        if tx_type == "refund":
            # refunds file under the ORIGINAL's category as of now — stats net
            # by the original anyway, so no suggestion noise for the refund row
            cat = db.get(Category, refund_original.category_id) if refund_original.category_id else None
            cat_warning = ""

        # Actual occurrence time — the classifier resolves relative dates
        # ("昨天", "上周二") to absolute YYYY-MM-DD; falls back to now. A
        # receipt-sourced time (local, from the flow's hitl fields) converts
        # to naive UTC via the client tz_offset. Parsed BEFORE the conversion
        # so a backdated rate fetch can key on the txn's own day — the ③
        # switch-ledger path records without an explicit rate and would
        # otherwise convert at today's rate.
        raw_dt = _parse_txn_date(data.get("date"))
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

        manual_rate = Decimal(str(data["exchange_rate"])) if data.get("exchange_rate") else None
        try:
            computed_rate, base_amount = _compute_base(amt, cur, ledger_currency, manual_rate, on_date)
        except RateFetchError as exc:
            return {"reply": tr(lang, "txn.rate_fetch_failed", error=exc),
                    "intent": "record_transaction"}

        if refund_original is not None:
            try:
                check_refund_cap(db, refund_original, amt, cur, base_amount)
            except HTTPException as exc:
                return {"reply": f"❌ {exc.detail} 这笔退款没有记录。", "intent": "record_transaction"}

        foreign_cur = cur if cur != ledger_currency else None
        foreign_rate = Decimal(str(data.get("foreign_currency_rate"))) if data.get("foreign_currency_rate") else (computed_rate if cur != ledger_currency else None)

        # first proxy txn of the user lazily creates the fixed surplus
        # category 「代购收入」 (PROXY §5.5) — same call the REST router makes
        if tx_type in ("proxy_out", "proxy_in"):
            ensure_proxy_income_category(db, state_user_id)

        tx = Transaction(
            type=tx_type, ledger_id=ledger_id,
            category_id=(refund_original.category_id if refund_original is not None else (cat.id if cat else None)),
            user_id=state.get("user_id"),
            account_id=account.id, to_account_id=to_account.id if to_account else None,
            refunded_txn_id=refund_original.id if refund_original is not None else None,
            proxy_txn_id=proxy_advance.id if proxy_advance is not None else None,
            to_amount=to_amount_val, to_currency=to_currency_val,
            original_amount=amt, currency=cur,
            exchange_rate=computed_rate, base_amount=base_amount, base_currency=ledger_currency,
            title=data.get("title") or (refund_original.title if refund_original is not None else None),
            merchant=data.get("merchant") or (refund_original.merchant if refund_original is not None else None),
            notes=data.get("notes"),
            item_lines=data.get("item_lines"),  # receipt line items survive the resume path too
            foreign_currency=foreign_cur, foreign_currency_rate=foreign_rate,
            txn_date=txn_dt,
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)

        # When this node records a receipt flow's HITL answer (the resume may
        # re-classify parse_receipt → record_transaction), the image travels
        # in state — bind it so the txn keeps its receipt photo. Best-effort.
        if state.get("image_path"):
            attachment_storage.bind_image_to_txn(db, tx.id, state.get("user_id"), state.get("image_path"))

        if refund_original is not None:
            # net AFTER this refund: Σ includes it (already committed).
            # Same-currency legs quote the original-currency difference too —
            # that is the number that matches the user's fee intuition
            sum_orig, _, all_same = refund_legs(db, refund_original)
            refunded = refunded_base_total(db, refund_original.id)
            label = refund_original.title or refund_original.merchant or "原支出"
            back = (
                f"↩ {refund_original.txn_date:%Y-%m-%d} {float(refund_original.original_amount):g} {refund_original.currency}"
            )
            if all_same and cur.upper() == (refund_original.currency or "").upper():
                back += f" · 原币净支出 {float(refund_original.original_amount - sum_orig):g} {refund_original.currency}"
            back += f" · 账本币净支出 {float(refund_original.base_amount - refunded):g} {ledger_currency}"
            reply = (
                f"✅ 已记录退款 {amt} {cur} · 冲减「{label}」(#{refund_original.id})\n{back}"
            )
        elif proxy_advance is not None:
            # settlement AFTER this leg: Σ includes it (already committed);
            # NO cap — a negative net IS the surplus (代购收入), a positive
            # one the pending shortfall (认赔后进垫付月支出)
            sum_orig, sum_base, all_same = proxy_repayment_totals(db, proxy_advance)
            label = proxy_advance.title or proxy_advance.merchant or "代购垫付"
            reply = f"✅ 已记录代购回款 {amt} {cur} · 冲抵「{label}」(#{proxy_advance.id})"
            if all_same and cur.upper() == (proxy_advance.currency or "").upper():
                net = float(proxy_advance.original_amount) - float(sum_orig)
                if net < 0:
                    reply += f"\n💰 差价 +{abs(net):g} {cur}（计入「代购收入」，与汇率无关）"
                elif net > 0:
                    reply += (f"\n⏳ 还差 {net:g} {cur} 未回"
                              f"（垫付认赔后计入 {proxy_advance.txn_date:%Y-%m} 支出）")
                else:
                    reply += "\n✅ 恰好结清"
            else:
                net = float(proxy_advance.base_amount) - float(sum_base)
                if net < 0:
                    reply += f"\n💰 差价 ≈ {abs(net):g} {ledger_currency}（计入「代购收入」）"
                elif net > 0:
                    reply += (f"\n⏳ 还差 ≈ {net:g} {ledger_currency} 未回"
                              f"（垫付认赔后计入 {proxy_advance.txn_date:%Y-%m} 支出）")
                else:
                    reply += "\n✅ 恰好结清"
        elif tx_type == "proxy_out":
            reply = f"✅ 已记录代购垫付 {amt} {cur} · {cat.name if cat else '未分类'}"
            reply += "\n⏳ 回款时说「他把代购的钱转我了」，差价会自动计入「代购收入」"
        else:
            cat_label = cat.name if cat else tr(lang, "txn.uncategorized")
            reply = tr(lang, "txn.recorded", type=tx_type, category=cat_label, amount=amt, currency=cur)
        if data.get("ledger_id") and data.get("ledger_id") != state.get("current_ledger_id"):
            switched = next((l for l in _user_ledgers(state.get("user_id")) if l["id"] == data["ledger_id"]), None)
            if switched:
                reply += tr(lang, "txn.ledger_switched", name=switched["name"], currency=switched["currency"])
        if txn_dt is not None and txn_dt.date() < datetime.utcnow().date():
            reply += tr(lang, "txn.backdate", date=txn_dt.strftime("%Y-%m-%d"))
        if to_account is not None:
            reply += f"\n{account.name} → {to_account.name}"
            if to_amount_val is not None:
                reply += f"（到账 {to_amount_val} {to_currency_val}）"
            elif to_currency_val is not None:
                reply += "（到账金额待折算，可编辑补填）"
            if invalid_to_amount:
                reply += "\n⚠️ 到账金额无效，未记录；可在交易编辑里补填到账金额"
        else:
            # Echo the resolved account — especially important when the name
            # was typo-matched, so the user can catch a wrong resolution.
            reply += tr(lang, "txn.echo_account", account=account.name)
        if cur != ledger_currency:
            reply += tr(lang, "txn.approx_base", amount=base_amount, currency=ledger_currency)
        reply += f"\n#ID{tx.id}"
        reply += cat_warning
        if refund_original is None and proxy_advance is None:
            # the original expense would false-positive as a near-duplicate;
            # a proxy_in shares merchant/title with its advance by nature
            reply += _dup_warning(tx, state.get("user_id"), lang)
        # A mismatch-flow ledger switch moved the active ledger — propagate
        # the new one into the graph state so the runtime response (and the
        # frontend's cached active ledger) follows.
        result = {"reply": reply}
        if cat_warning:
            result["correction_hint"] = {"tx_id": tx.id}
        if data.get("ledger_id") and data["ledger_id"] != state.get("current_ledger_id"):
            switched = next(
                (l for l in _user_ledgers(state.get("user_id")) if l["id"] == data["ledger_id"]), None
            )
            if switched:
                result.update({
                    "current_ledger_id": switched["id"],
                    "current_ledger_name": switched["name"],
                    "current_ledger_currency": switched["currency"],
                })
        return result
    except Exception as e:
        db.rollback()
        return {"reply": tr(lang, "txn.record_failed", error=e)}
    finally:
        db.close()


async def query_transactions_node(state: LedgerGraphState) -> dict:
    data = state.get("preliminary_data", {})
    category_id = None
    uncategorized = False
    cat_name = (data.get("category") or "").strip()
    if cat_name == "未分类":
        # 报表的「未分类」行 = category_id 为 NULL 的交易，不是某个同名分类
        uncategorized = True
    elif cat_name:
        db = _get_session()
        try:
            cat = _resolve_category(db, cat_name, state.get("user_id"))
        finally:
            db.close()
        if cat is None:
            return {"reply": f"没有叫「{cat_name}」的分类，可以说「分类列表」看看有哪些。"}
        category_id = cat.id
    account_id = None
    acc_name = (data.get("account") or "").strip()
    if acc_name:
        db = _get_session()
        try:
            account, acc_reason = _resolve_account(db, acc_name, state.get("user_id"))
            if account is None:
                return {"reply": _account_clarify_text(db, acc_name, state.get("user_id"), acc_reason)}
        finally:
            db.close()
        account_id = account.id
    ledger_id = state.get("current_ledger_id")
    ledger_label = None
    if (data.get("target_ledger") or "").strip() or (state.get("last_report_ledger") or {}).get("id"):
        # a follow-up to a report keeps that report's ledger scope (explicit
        # target_ledger, or the fresh inherited one); lazy import — reports
        # imports _user_ledgers from this module
        from app.agent.graphs.nodes.reports import _resolve_report_ledger

        led, err = _resolve_report_ledger(state, data)
        if err:
            return {"reply": err}
        ledger_id = led["id"]
        if led["id"] != state.get("current_ledger_id"):
            ledger_label = led["name"]
    order = (data.get("order") or "").strip()
    invoke_args = {
        "ledger_id": ledger_id,
        "tx_type": data.get("type"),
        "category_id": category_id,
        "uncategorized": uncategorized,
        "account_id": account_id,
        "limit": data.get("limit", 10),
        "order_by": order or None,
    }
    done = observe_query("query-transactions", invoke_args)
    r = json.loads(qt.invoke(invoke_args))
    done({"returned": len(r) if isinstance(r, list) else 0,
          "error": r.get("error") if isinstance(r, dict) else None})
    if isinstance(r, dict) and "error" in r:
        return {"reply": f"查询失败: {r['error']}"}
    if not r:
        return {"reply": "没有匹配的交易记录。"}
    scope = f"账本 {ledger_label} " if ledger_label else ""
    order_label = {"amount_desc": "金额最高", "amount_asc": "金额最低"}.get(order)
    lines = [f"📋 {scope}{order_label or '最近'} {len(r)} 笔交易："]
    for tx in r:
        emoji = {"expense": "💸", "income": "💰", "transfer": "🔄"}.get(tx.get("type",""), "📝")
        # amount-ranked rows mix original currencies — disclose the comparable base value
        approx = (f" (≈ {tx.get('base_amount')} {tx.get('base_currency')})"
                  if order_label and tx.get("currency") and tx.get("currency") != tx.get("base_currency") else "")
        lines.append(f"{emoji} {tx.get('amount')}{tx.get('currency','')} {tx.get('title') or tx.get('merchant') or ''} #{tx.get('id')}{approx}")
    return {"reply": "\n".join(lines)}


async def update_or_delete_node(state: LedgerGraphState) -> dict:
    # merge_resume_fields (not bare preliminary_data): the proxy-close
    # confirm round parks user_choice in hitl_data, and a PROSE answer rides
    # the gate→extractor path whose output never carries it — the record
    # node's merge keeps such parked markers alive
    data = merge_resume_fields(state)
    action = data.get("action", "")
    tx_id = data.get("tx_id")

    if not tx_id:
        return {"reply": "请提供要更新/删除的交易编号 #ID。"}

    if action == "delete":
        r = json.loads(delete_transaction.invoke({"tx_id": tx_id, "user_id": state.get("user_id")}))
        if r.get("ok"):
            return {"reply": f"✅ 已删除交易 #{tx_id}"}
        return {"reply": f"删除失败: {r.get('error')}"}

    elif action == "update":
        updates = data.get("updates") or {}
        if not isinstance(updates, dict) or all(v in (None, "", [], {}) for v in updates.values()):
            # Zero fields to change: a no-op PUT would report ✅ and mask a
            # misroute landing here with nothing to update. Ask which field
            # instead — the parked tx_id survives the standard resume merge;
            # after two asks fall back to a terminal how-to (refund re-ask
            # uses the same asked_count cap).
            if (state.get("asked_count") or 0) >= 2:
                return {"reply": f"请直接说明要改交易 #{tx_id} 的哪一项，例如「更新 #{tx_id} 金额 100」。"}
            return {
                "pending_interrupt_reason": (
                    f"要改交易 #{tx_id} 的哪一项？例如「金额 100」「分类改成餐饮」「备注打车」"),
                "intent": "update_or_delete_transaction",
                "preliminary_data": {"action": "update", "tx_id": tx_id},
            }
        # 认赔 close/reopen gates on one preview confirm — the shortfall
        # restates into the advance month, so the user sees the effect first.
        # Coerce first: the extractor may emit "true"/"false" strings, and a
        # truthy "false" would close when the user meant reopen
        if "proxy_closed" in updates:
            v = updates["proxy_closed"]
            updates["proxy_closed"] = v is True or (
                isinstance(v, str) and v.strip().lower() in ("true", "1")
            )
            early = _proxy_close_flow(state, data, tx_id, updates)
            if early is not None:
                return early
        # user_id MUST come last: updates is classifier free-form output and
        # must never override the server-side identity
        invoke_args = {"tx_id": tx_id, **updates, "user_id": state.get("user_id")}
        r = json.loads(update_transaction.invoke(invoke_args))
        if r.get("ok"):
            if "proxy_closed" in updates and updates["proxy_closed"]:
                return {"reply": f"✅ 已认赔关闭 #{tx_id}，缺口将计入垫付当月支出（回款会自动冲减；说「重开 #{tx_id}」可撤销）"}
            if "proxy_closed" in updates:
                return {"reply": f"✅ 已重开 #{tx_id}，回到等待回款状态"}
            return {"reply": f"✅ 已更新交易 #{tx_id}"}
        return {"reply": f"更新失败: {r.get('error')}"}

    return {"reply": "请指定操作：更新 #ID 金额 100 或 删除 #ID"}
