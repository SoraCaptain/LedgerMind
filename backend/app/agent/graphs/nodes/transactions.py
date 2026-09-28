"""Transaction handler nodes — record (with HITL + currency-mismatch flow), query, update/delete."""

import json
from datetime import datetime, timedelta
from decimal import Decimal

from app.agent.graphs.resolvers import (
    _account_clarify_text,
    _resolve_account,
    _resolve_category,
)
from app.agent.graphs.utils import _parse_txn_date, merge_resume_fields
from app.agent.state import LedgerGraphState
from app.agent.tools.transactions_tools import (
    _compute_base,
    _get_session,
    delete_transaction,
    query_transactions as qt,
    update_transaction,
)
from app.models.category import Category
from app.models.transaction import Transaction
from app.schemas.transaction import normalize_txn_date
from app.services import attachment_storage
from app.services.exchange_rate import get_rate


async def record_transaction_node(state: LedgerGraphState) -> dict:
    """Record a transaction. If missing fields or currency mismatch, trigger HITL."""
    data = merge_resume_fields(state)
    ledger_currency = state.get("current_ledger_currency", "")

    # ── Missing field check ──
    amount = data.get("amount")
    if amount is None or float(amount) <= 0:
        return {
            "pending_interrupt_reason": "这笔的金额是多少？",
            "intent": "record_transaction",
            "preliminary_data": data,
        }

    currency = data.get("currency") or ledger_currency
    data["currency"] = currency.upper()

    account = data.get("account")
    if not account:
        return {
            "pending_interrupt_reason": "用哪个账户付款？",
            "intent": "record_transaction",
            "preliminary_data": data,
        }

    if (data.get("type") or "expense") == "transfer" and not data.get("to_account"):
        return {
            "pending_interrupt_reason": "转入哪个账户？",
            "intent": "record_transaction",
            "preliminary_data": data,
        }

    # ── Currency mismatch check ──
    if state.get("currency_mismatch") and currency.upper() != ledger_currency:
        asked = state.get("asked_count", 0)
        if asked == 0:
            # First ask: want to switch or keep?
            return {
                "pending_interrupt_reason": (
                    f"当前账本是 {ledger_currency}，你输入了 {currency}。是要：\n"
                    f"① 保留 {currency} 记账（给汇率）\n"
                    f"② 我去查实时汇率给你确认\n"
                    f"③ 切到其他账本\n"
                    f"回复 ①/②/③"
                ),
                "intent": "record_transaction",
                "preliminary_data": data,
                "asked_count": 1,
            }
        elif asked == 1:
            # Second ask: rate input or switch
            user_answer = state.get("text", "").strip()
            if user_answer in ("1", "①"):
                return {
                    "pending_interrupt_reason": f"请输入 {currency}→{ledger_currency} 的汇率：",
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "user_choice": "user_rate"},
                    "asked_count": 2,
                }
            elif user_answer in ("2", "②"):
                rate = get_rate(currency, ledger_currency)
                if rate is None:
                    return {"reply": f"无法获取 {currency}→{ledger_currency} 汇率", "intent": "record_transaction"}
                return {
                    "pending_interrupt_reason": f"{currency}→{ledger_currency} = {rate}。按 {rate} 入账，确认？(yes/no)",
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "exchange_rate": rate, "foreign_currency": currency, "foreign_currency_rate": rate, "user_choice": "agent_rate"},
                    "asked_count": 2,
                }
            elif user_answer in ("3", "③"):
                return {"reply": "好的，请发送「切换账本 <名称>」切换到其他账本。", "intent": "record_transaction"}
        elif asked >= 2:
            # Confirm rate
            user_answer = state.get("text", "").strip()
            if data.get("user_choice") == "user_rate":
                try:
                    rate = float(user_answer)
                    data["exchange_rate"] = rate
                    data["foreign_currency"] = currency
                    data["foreign_currency_rate"] = rate
                except ValueError:
                    return {"pending_interrupt_reason": "请输入有效数字作为汇率：", "intent": "record_transaction", "preliminary_data": data, "asked_count": 2}
            elif data.get("user_choice") == "agent_rate":
                if user_answer.lower() not in ("yes", "y", "是", "确认", "ok"):
                    return {"reply": "已取消该笔记账。"}
            data["asked_count"] = 0

    # ── Execute record ──

    db = _get_session()
    try:
        amt = Decimal(str(data.get("amount", 0)))
        cur = (data.get("currency") or ledger_currency).upper()
        tx_type = data.get("type", "expense")
        ledger_id = state.get("current_ledger_id")
        if not ledger_id:
            return {"reply": "你还没有账本。请先创建账本：告诉我名称和货币，例如「创建账本 日常 HKD」"}

        acc_name = data.get("account", "")
        state_user_id = state.get("user_id")
        account, acc_reason = _resolve_account(db, acc_name, state_user_id)
        if account is None:
            return {"reply": _account_clarify_text(db, acc_name, state_user_id, acc_reason)}

        to_account = None
        if tx_type == "transfer":
            to_name = data.get("to_account")
            to_account, to_reason = _resolve_account(db, to_name, state_user_id)
            if to_account is None:
                return {"reply": _account_clarify_text(db, to_name, state_user_id, to_reason, role="转入")}
            if to_account.id == account.id:
                return {"reply": "转出和转入不能是同一个账户，请换一个转入账户。"}

        cat_name = (data.get("category") or "").strip()
        cat = _resolve_category(db, cat_name, state.get("user_id"))
        # never drop an unmatched category silently — the user said WHAT it
        # was; surfacing the miss lets them fix it (edit dialog) or rephrase
        cat_warning = ""
        if cat_name and cat is None:
            avail = [
                c.name
                for c in db.query(Category)
                .filter(Category.user_id == state.get("user_id"))
                .order_by(Category.id)
                .limit(10)
                .all()
            ]
            avail_line = "、".join(avail) if avail else "（无）"
            cat_warning = f"\n⚠️ 分类「{cat_name}」未匹配到，已记为「其它」。可用分类：{avail_line}"

        manual_rate = Decimal(str(data["exchange_rate"])) if data.get("exchange_rate") else None
        computed_rate, base_amount = _compute_base(amt, cur, ledger_currency, manual_rate)

        foreign_cur = cur if cur != ledger_currency else None
        foreign_rate = Decimal(str(data.get("foreign_currency_rate"))) if data.get("foreign_currency_rate") else (computed_rate if cur != ledger_currency else None)

        # Actual occurrence time — the classifier resolves relative dates
        # ("昨天", "上周二") to absolute YYYY-MM-DD; falls back to now. A
        # receipt-sourced time (local, from the flow's hitl fields) converts
        # to naive UTC via the client tz_offset.
        raw_dt = _parse_txn_date(data.get("date"))
        if raw_dt is not None and (raw_dt.hour, raw_dt.minute) != (0, 0):
            tz = state.get("tz_offset")
            if isinstance(tz, (int, float)):
                raw_dt = raw_dt + timedelta(minutes=tz)
        txn_dt = normalize_txn_date(raw_dt)

        tx = Transaction(
            type=tx_type, ledger_id=ledger_id, category_id=cat.id if cat else None,
            user_id=state.get("user_id"),
            account_id=account.id, to_account_id=to_account.id if to_account else None,
            original_amount=amt, currency=cur,
            exchange_rate=computed_rate, base_amount=base_amount, base_currency=ledger_currency,
            title=data.get("title"), merchant=data.get("merchant"), notes=data.get("notes"),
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

        reply = f"✅ 已记录 {tx_type} · {cat.name if cat else '其它'} · {amt} {cur}"
        if txn_dt is not None and txn_dt.date() < datetime.utcnow().date():
            reply += f"\n📅 交易日期 {txn_dt.strftime('%Y-%m-%d')}"
        if to_account is not None:
            reply += f"\n{account.name} → {to_account.name}"
        else:
            # Echo the resolved account — especially important when the name
            # was typo-matched, so the user can catch a wrong resolution.
            reply += f"\n💳 {account.name}"
        if cur != ledger_currency:
            reply += f" (≈ {base_amount} {ledger_currency})"
        reply += f"\n#ID{tx.id}"
        reply += cat_warning
        return {"reply": reply}
    except Exception as e:
        db.rollback()
        return {"reply": f"记账失败: {e}"}
    finally:
        db.close()


async def query_transactions_node(state: LedgerGraphState) -> dict:
    data = state.get("preliminary_data", {})
    r = json.loads(qt.invoke({"ledger_id": state.get("current_ledger_id"), "tx_type": data.get("type"), "limit": data.get("limit", 10)}))
    if isinstance(r, dict) and "error" in r:
        return {"reply": f"查询失败: {r['error']}"}
    if not r:
        return {"reply": "没有匹配的交易记录。"}
    lines = [f"📋 最近 {len(r)} 笔交易："]
    for tx in r:
        emoji = {"expense": "💸", "income": "💰", "transfer": "🔄"}.get(tx.get("type",""), "📝")
        lines.append(f"{emoji} {tx.get('amount')}{tx.get('currency','')} {tx.get('title','') or tx.get('merchant','')} #{tx.get('id')}")
    return {"reply": "\n".join(lines)}


async def update_or_delete_node(state: LedgerGraphState) -> dict:
    data = state.get("preliminary_data", {})
    action = data.get("action", "")
    tx_id = data.get("tx_id")

    if not tx_id:
        return {"reply": "请提供要更新/删除的交易编号 #ID。"}

    if action == "delete":
        r = json.loads(delete_transaction.invoke({"tx_id": tx_id}))
        if r.get("ok"):
            return {"reply": f"✅ 已删除交易 #{tx_id}"}
        return {"reply": f"删除失败: {r.get('error')}"}

    elif action == "update":
        updates = data.get("updates", {})
        invoke_args = {"tx_id": tx_id, **updates}
        r = json.loads(update_transaction.invoke(invoke_args))
        if r.get("ok"):
            return {"reply": f"✅ 已更新交易 #{tx_id}"}
        return {"reply": f"更新失败: {r.get('error')}"}

    return {"reply": "请指定操作：更新 #ID 金额 100 或 删除 #ID"}
