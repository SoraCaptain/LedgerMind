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
from app.agent.tools.analysis_tools import find_duplicates_tool
from app.agent.tools.transactions_tools import (
    _compute_base,
    _get_session,
    delete_transaction,
    query_transactions as qt,
    update_transaction,
)
from app.core.config import settings
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.transaction import normalize_txn_date
from app.services import attachment_storage
from app.services.exchange_rate import get_rate
from app.services.suggestions import (
    strong_suggestion,
    suggest_category,
    top_account_options,
)


def _user_ledgers(uid) -> list[dict]:
    if uid is None:
        return []
    db = _get_session()
    try:
        return [
            {"id": l.id, "name": l.name, "currency": l.currency}
            for l in db.query(Ledger).filter(Ledger.owner_id == uid).order_by(Ledger.id).all()
        ]
    finally:
        db.close()


def _find_ledger(name: str, uid) -> dict | None:
    name = (name or "").strip()
    if not name:
        return None
    for l in _user_ledgers(uid):
        if name == l["name"] or name in l["name"] or l["name"] in name:
            return l
    return None


def _switch_active_ledger(uid, target: dict) -> None:
    if uid is None:
        return
    db = _get_session()
    try:
        u = db.get(User, uid)
        if u is not None:
            u.last_ledger_id = target["id"]
            db.commit()
    finally:
        db.close()


def _dup_warning(tx: Transaction, uid) -> str:
    """Double-send warning for a just-recorded txn. The record has already
    succeeded — a check failure must stay silent, never eat the reply."""
    try:
        r = json.loads(find_duplicates_tool.invoke({"tx_id": tx.id, "user_id": uid}))
        dups = r.get("duplicates") or []
        if dups:
            return f"\n⚠️ 与交易 #{dups[0]['tx_id']} 疑似重复发送（若确为两笔请忽略）"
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


def _ledger_options(state: LedgerGraphState, ledgers: list[dict]) -> list[dict]:
    """Ledger quick options (the current one excluded — switching to it is
    what triggered the question)."""
    return [
        {"label": f"{l['name']}（{l['currency']}）", "value": l["name"]}
        for l in ledgers
        if l["id"] != state.get("current_ledger_id")
    ]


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
            "pending_interrupt_reason": "用哪个账户付款？（或直接输入其他账户）",
            "interrupt_payload": {"options": _account_options(state, data)},
            "intent": "record_transaction",
            "preliminary_data": data,
        }

    if (data.get("type") or "expense") == "transfer" and not data.get("to_account"):
        return {
            "pending_interrupt_reason": "转入哪个账户？（或直接输入其他账户）",
            "interrupt_payload": {"options": _account_options(state, data)},
            "intent": "record_transaction",
            "preliminary_data": data,
        }

    # ── Currency mismatch check ──
    # Objective comparison only: the classifier's currency_mismatch flag gets
    # re-evaluated (to False) on every HITL resume, which used to skip this
    # block and record straight into the current ledger.
    if currency.upper() != ledger_currency:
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
                "interrupt_payload": {"options": [
                    {"label": f"① 保留 {currency}（给汇率）", "value": "1"},
                    {"label": "② 查实时汇率确认", "value": "2"},
                    {"label": "③ 切到其他账本", "value": "3"},
                ]},
                "intent": "record_transaction",
                "preliminary_data": data,
                "asked_count": 1,
            }
        # Resume rounds. Branch on user_choice — NOT on asked parity: the
        # runtime bumps asked_count +1 when saving each pending question, so
        # an "asked == 1" menu round comes back as 2 and used to fall through
        # the rate-confirm block straight into recording.
        user_answer = state.get("text", "").strip()
        if data.get("user_choice") == "switch_ledger":
            target = _find_ledger(user_answer, state.get("user_id"))
            if target is None:
                ledgers = _user_ledgers(state.get("user_id"))
                lines = "\n".join(f"· {l['name']}（{l['currency']}）" for l in ledgers)
                return {
                    "pending_interrupt_reason": f"没找到账本「{user_answer}」。切到哪本？\n{lines}\n回复账本名即可。",
                    "interrupt_payload": {"options": _ledger_options(state, ledgers)},
                    "intent": "record_transaction",
                    "preliminary_data": data,
                    "asked_count": 2,
                }
            _switch_active_ledger(state.get("user_id"), target)
            # record into the target ledger from here on
            ledger_currency = target["currency"]
            data["ledger_id"] = target["id"]
        elif data.get("user_choice") == "user_rate":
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
        else:
            # menu-answer round (no user_choice yet)
            if user_answer in ("1", "①"):
                return {
                    "pending_interrupt_reason": f"请输入 {currency}→{ledger_currency} 的汇率：",
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "user_choice": "user_rate"},
                    "asked_count": 2,
                }
            elif user_answer in ("2", "②"):
                # a backdated record converts at the rate of the day it
                # happened, not today's. Pre-tz date part: near-midnight
                # receipt times may quote the adjacent day's reference.
                raw_dt = _parse_txn_date(data.get("date"))
                on_date = (
                    raw_dt.date().isoformat()
                    if raw_dt is not None and raw_dt.date() < datetime.utcnow().date()
                    else None
                )
                rate = get_rate(currency, ledger_currency, on_date)
                if rate is None and on_date:
                    # historical miss (non-ECB pair) — quote today's, disclosed,
                    # instead of dead-ending the flow with no way forward
                    rate = get_rate(currency, ledger_currency)
                    if rate is not None:
                        return {
                            "pending_interrupt_reason": (
                                f"{on_date} 当日汇率不可用，今日 {currency}→{ledger_currency} = {rate}。按 {rate} 入账，确认？或回复 ① 手动给汇率 (yes/no)"
                            ),
                            "interrupt_payload": {"options": [
                                {"label": "确认入账", "value": "yes"},
                                {"label": "取消", "value": "no"},
                            ]},
                            "intent": "record_transaction",
                            "preliminary_data": {**data, "exchange_rate": rate, "foreign_currency": currency, "foreign_currency_rate": rate, "user_choice": "agent_rate"},
                            "asked_count": 2,
                        }
                if rate is None:
                    return {"reply": f"无法获取 {currency}→{ledger_currency} 汇率", "intent": "record_transaction"}
                return {
                    "pending_interrupt_reason": f"{currency}→{ledger_currency} = {rate}。按 {rate} 入账，确认？(yes/no)",
                    "interrupt_payload": {"options": [
                        {"label": "确认入账", "value": "yes"},
                        {"label": "取消", "value": "no"},
                    ]},
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "exchange_rate": rate, "foreign_currency": currency, "foreign_currency_rate": rate, "user_choice": "agent_rate"},
                    "asked_count": 2,
                }
            elif user_answer in ("3", "③"):
                ledgers = _user_ledgers(state.get("user_id"))
                lines = "\n".join(f"· {l['name']}（{l['currency']}）" for l in ledgers) or "·（无其他账本）"
                return {
                    "pending_interrupt_reason": f"切到哪本账本？切好后这笔会自动记入该账本：\n{lines}\n回复账本名即可。",
                    "interrupt_payload": {"options": _ledger_options(state, ledgers)},
                    "intent": "record_transaction",
                    "preliminary_data": {**data, "user_choice": "switch_ledger"},
                    "asked_count": 2,
                }
            elif data.get("exchange_rate") is None:
                # unrecognized answer with no new info — re-ask the menu
                # instead of silently recording
                return {
                    "pending_interrupt_reason": f"请回复 ①/②/③：① 保留 {currency} 记账（给汇率）② 查实时汇率确认 ③ 切到其他账本",
                    "interrupt_payload": {"options": [
                        {"label": f"① 保留 {currency}（给汇率）", "value": "1"},
                        {"label": "② 查实时汇率确认", "value": "2"},
                        {"label": "③ 切到其他账本", "value": "3"},
                    ]},
                    "intent": "record_transaction",
                    "preliminary_data": data,
                    "asked_count": 2,
                }

    # ── Execute record ──

    db = _get_session()
    try:
        amt = Decimal(str(data.get("amount", 0)))
        cur = (data.get("currency") or ledger_currency).upper()
        tx_type = data.get("type", "expense")
        # data["ledger_id"] is set when the currency-mismatch flow switched
        # ledgers — record there instead of the (former) active one
        ledger_id = data.get("ledger_id") or state.get("current_ledger_id")
        if not ledger_id:
            return {"reply": "你还没有账本。请先创建账本：告诉我名称和货币，例如「创建账本 日常 HKD」"}
        state_user_id = state.get("user_id")
        # data["ledger_id"] only ever comes from server-side HITL switches, but
        # scope it anyway: a txn must never land in another user's ledger
        ledger = db.get(Ledger, ledger_id)
        if not ledger or ledger.owner_id != state_user_id:
            return {"reply": f"账本 #{ledger_id} 不存在或不属于你，请重试或先切换账本。"}

        acc_name = data.get("account", "")
        account, acc_reason = _resolve_account(db, acc_name, state_user_id)
        if account is None:
            return {"reply": _account_clarify_text(db, acc_name, state_user_id, acc_reason)}

        to_account = None
        to_amount_val: Decimal | None = None
        to_currency_val: str | None = None
        invalid_to_amount = False
        if tx_type == "transfer":
            to_name = data.get("to_account")
            to_account, to_reason = _resolve_account(db, to_name, state_user_id)
            if to_account is None:
                return {"reply": _account_clarify_text(db, to_name, state_user_id, to_reason, role="转入")}
            if to_account.id == account.id:
                return {"reply": "转出和转入不能是同一个账户，请换一个转入账户。"}
            # A transfer leaves the from-account in its own currency — any
            # other currency corrupts the from-side balance.
            from_cur = (account.default_currency or settings.BASE_CURRENCY).upper()
            if cur != from_cur:
                return {"reply": (
                    f"{account.name} 是 {from_cur} 账户，转出金额需用 {from_cur}（本次按 {cur} 记）。"
                    f"请用 {from_cur} 金额重发，例如「{account.name}转{to_account.name} 5000 {from_cur}」。"
                )}
            # The received amount exists only when the destination currency
            # differs; to_currency is derived from the account, never modeled.
            dest_cur = (to_account.default_currency or settings.BASE_CURRENCY).upper()
            raw_to_amount = data.get("to_amount")
            if raw_to_amount is not None and dest_cur != cur:
                try:
                    to_amount_val = Decimal(str(raw_to_amount))
                except Exception:
                    to_amount_val = None
                if to_amount_val is not None and (not to_amount_val.is_finite() or to_amount_val <= 0):
                    to_amount_val = None
                if to_amount_val is not None:
                    to_currency_val = dest_cur
                else:
                    invalid_to_amount = True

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
                why = f"分类「{cat_name}」未匹配到，" if cat_name else ""
                cat_warning = f"\n{why}按历史记为「{cat.name}」（如不对，回复分类名即可修正）"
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
                avail_line = "、".join(avail) if avail else "（无）"
                cat_warning = f"\n⚠️ 分类「{cat_name}」未匹配到，已记为「未分类」。可用分类：{avail_line}（回复分类名即可修正）"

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
        computed_rate, base_amount = _compute_base(amt, cur, ledger_currency, manual_rate, on_date)

        foreign_cur = cur if cur != ledger_currency else None
        foreign_rate = Decimal(str(data.get("foreign_currency_rate"))) if data.get("foreign_currency_rate") else (computed_rate if cur != ledger_currency else None)

        tx = Transaction(
            type=tx_type, ledger_id=ledger_id, category_id=cat.id if cat else None,
            user_id=state.get("user_id"),
            account_id=account.id, to_account_id=to_account.id if to_account else None,
            to_amount=to_amount_val, to_currency=to_currency_val,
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

        reply = f"✅ 已记录 {tx_type} · {cat.name if cat else '未分类'} · {amt} {cur}"
        if data.get("ledger_id") and data.get("ledger_id") != state.get("current_ledger_id"):
            switched = next((l for l in _user_ledgers(state.get("user_id")) if l["id"] == data["ledger_id"]), None)
            if switched:
                reply += f"\n🔀 已切换到账本「{switched['name']}」（{switched['currency']}），之后的记账也在这本"
        if txn_dt is not None and txn_dt.date() < datetime.utcnow().date():
            reply += f"\n📅 交易日期 {txn_dt.strftime('%Y-%m-%d')}"
        if to_account is not None:
            reply += f"\n{account.name} → {to_account.name}"
            if to_amount_val is not None:
                reply += f"（到账 {to_amount_val} {to_currency_val}）"
            if invalid_to_amount:
                reply += "\n⚠️ 到账金额无效，未记录；可在交易编辑里补填到账金额"
        else:
            # Echo the resolved account — especially important when the name
            # was typo-matched, so the user can catch a wrong resolution.
            reply += f"\n💳 {account.name}"
        if cur != ledger_currency:
            reply += f" (≈ {base_amount} {ledger_currency})"
        reply += f"\n#ID{tx.id}"
        reply += cat_warning
        reply += _dup_warning(tx, state.get("user_id"))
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
        return {"reply": f"记账失败: {e}"}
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
    r = json.loads(qt.invoke({
        "ledger_id": ledger_id,
        "tx_type": data.get("type"),
        "category_id": category_id,
        "uncategorized": uncategorized,
        "account_id": account_id,
        "limit": data.get("limit", 10),
    }))
    if isinstance(r, dict) and "error" in r:
        return {"reply": f"查询失败: {r['error']}"}
    if not r:
        return {"reply": "没有匹配的交易记录。"}
    scope = f"账本 {ledger_label} " if ledger_label else ""
    lines = [f"📋 {scope}最近 {len(r)} 笔交易："]
    for tx in r:
        emoji = {"expense": "💸", "income": "💰", "transfer": "🔄"}.get(tx.get("type",""), "📝")
        lines.append(f"{emoji} {tx.get('amount')}{tx.get('currency','')} {tx.get('title') or tx.get('merchant') or ''} #{tx.get('id')}")
    return {"reply": "\n".join(lines)}


async def update_or_delete_node(state: LedgerGraphState) -> dict:
    data = state.get("preliminary_data", {})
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
        updates = data.get("updates", {})
        # user_id MUST come last: updates is classifier free-form output and
        # must never override the server-side identity
        invoke_args = {"tx_id": tx_id, **updates, "user_id": state.get("user_id")}
        r = json.loads(update_transaction.invoke(invoke_args))
        if r.get("ok"):
            return {"reply": f"✅ 已更新交易 #{tx_id}"}
        return {"reply": f"更新失败: {r.get('error')}"}

    return {"reply": "请指定操作：更新 #ID 金额 100 或 删除 #ID"}
