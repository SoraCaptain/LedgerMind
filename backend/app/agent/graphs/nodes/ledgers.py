"""Ledger lifecycle nodes — create (HITL + default category/account seeds), rename, delete (HITL confirm)."""

import json

from app.agent.graphs.resolvers import _resolve_ledger
from app.agent.i18n import lang_of, ledger_names, tr
from app.agent.state import LedgerGraphState
from app.agent.tools.ledgers_tools import (
    delete_ledger_tool,
    list_ledgers_tool,
    update_ledger_tool,
)
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.ledger import Ledger
from app.models.scheduled_txn import ScheduledTxn
from app.models.transaction import Transaction
from app.models.user import User


async def create_ledger_node(state: LedgerGraphState) -> dict:
    """Create a new ledger for the user. Uses HITL when name/currency are missing."""
    lang = lang_of(state)
    data = state.get("preliminary_data", {}) or {}
    user_id = state.get("user_id")
    asked = state.get("asked_count", 0)
    name = (data.get("name") or "").strip()
    currency = (data.get("currency") or "").strip().upper()

    # Safety valve: too many retries
    if asked > 3:
        return {"reply": tr(lang, "ledger.create_retry")}

    # HITL round: missing name
    if not name:
        return {
            "pending_interrupt_reason": tr(lang, "ledger.ask_name_currency"),
            "intent": "create_ledger",
            "preliminary_data": data,
            "asked_count": asked + 1,
        }

    # HITL round: invalid currency (must be exactly 3 uppercase letters)
    if len(currency) != 3:
        return {
            "pending_interrupt_reason": tr(lang, "ledger.ask_currency", name=name),
            "intent": "create_ledger",
            "preliminary_data": {**data, "name": name},
            "asked_count": asked + 1,
        }

    # Execute: create ledger + seed default categories/accounts + auto-activate first ledger

    db = SessionLocal()
    try:
        existing = db.query(Ledger).filter(
            Ledger.owner_id == user_id, Ledger.name == name
        ).first()
        if existing:
            return {"reply": tr(lang, "ledger.exists", name=name)}

        ledger = Ledger(owner_id=user_id, name=name, currency=currency)
        db.add(ledger)
        db.flush()

        # Seed default categories, skipping any that already exist for this user
        default_pairs = [
            ("饮食", CategoryType.expense), ("交通", CategoryType.expense),
            ("购物", CategoryType.expense), ("娱乐", CategoryType.expense),
            ("住房", CategoryType.expense), ("医疗", CategoryType.expense),
            ("教育", CategoryType.expense), ("旅行", CategoryType.expense),
            ("工资", CategoryType.income), ("奖金", CategoryType.income),
            ("投资收益", CategoryType.income), ("转账", CategoryType.transfer),
            ("调整", CategoryType.adjustment),
        ]
        existing_names = {
            r[0] for r in db.query(Category.name).filter(
                Category.user_id == user_id,
                Category.name.in_([p[0] for p in default_pairs]),
            ).all()
        }
        for cat_name, cat_type in default_pairs:
            if cat_name not in existing_names:
                db.add(Category(user_id=user_id, name=cat_name, type=cat_type))

        # Seed default accounts on the user's first ledger — only if they have none.
        # Bilingual aliases keep LLM-normalized references (现金→cash) resolvable
        # without the old hardcoded map; a literal 'alipay' account still wins
        # over the alias (see _resolve_account's tier order).
        if not db.query(Account).filter(Account.user_id == user_id).first():
            db.add_all([
                Account(user_id=user_id, name="支付宝", type=AccountType.alipay, default_currency=currency, aliases=["alipay"]),
                Account(user_id=user_id, name="微信", type=AccountType.wechat, default_currency=currency, aliases=["wechat"]),
                Account(user_id=user_id, name="现金", type=AccountType.cash, default_currency=currency, aliases=["cash"]),
            ])

        # Auto-activate if first ledger
        u = db.get(User, user_id)
        if u and u.last_ledger_id is None:
            u.last_ledger_id = ledger.id
            db.add(u)

        db.commit()
        db.refresh(ledger)

        return {
            "reply": tr(lang, "ledger.created", name=name, currency=currency),
            "current_ledger_id": ledger.id,
            "current_ledger_name": name,
            "current_ledger_currency": currency,
        }
    except Exception as e:
        db.rollback()
        return {"reply": tr(lang, "ledger.create_failed", error=e)}
    finally:
        db.close()


async def update_ledger_node(state: LedgerGraphState) -> dict:
    """Rename a ledger (currency is immutable). HITL when fields are missing."""
    lang = lang_of(state)
    data = state.get("preliminary_data") or {}
    user_id = state.get("user_id")
    asked = state.get("asked_count", 0)

    if asked > 3:
        return {"reply": tr(lang, "ledger.rename_retry")}

    target_name = (data.get("target_name") or "").strip()
    new_name = (data.get("new_name") or "").strip()

    if not target_name:
        return {
            "pending_interrupt_reason": tr(lang, "ledger.ask_which"),
            "intent": "update_ledger",
            "preliminary_data": data,
            "asked_count": asked + 1,
        }
    if not new_name:
        return {
            "pending_interrupt_reason": tr(lang, "ledger.ask_new_name", name=target_name),
            "intent": "update_ledger",
            "preliminary_data": data,
            "asked_count": asked + 1,
        }

    leds = json.loads(list_ledgers_tool.invoke({"user_id": user_id}))
    tgt, reason = _resolve_ledger(leds, target_name, None)
    if tgt is None:
        available = ledger_names(leds, lang) or tr(lang, "common.none")
        if reason == "ambiguous":
            return {"reply": tr(lang, "ledger.rename_ambiguous", name=target_name, available=available)}
        return {"reply": tr(lang, "ledger.rename_not_found", name=target_name, available=available)}

    r = json.loads(update_ledger_tool.invoke({
        "ledger_id": tgt["id"], "name": new_name, "user_id": user_id,
    }))
    if not r.get("ok"):
        return {"reply": tr(lang, "ledger.rename_failed", error=r.get("error"))}
    if r.get("unchanged"):
        return {"reply": tr(lang, "ledger.rename_unchanged", name=tgt["name"])}
    out = {"reply": tr(lang, "ledger.renamed", old=r["old_name"], new=r["name"])}
    if state.get("current_ledger_id") == tgt["id"]:
        out["current_ledger_name"] = r["name"]
    return out


# Confirmation words for the delete flow (lowercased compare)
_DEL_YES = {"yes", "y", "是", "好", "确认", "确定", "ok", "嗯", "删", "删除", "确认删除"}
_DEL_NO = {"no", "n", "不", "否", "取消", "算了", "别", "别删", "不删"}


def _delete_interrupt(reason: str, data: dict, asked: int) -> dict:
    return {
        "pending_interrupt_reason": reason,
        "intent": "delete_ledger",
        "preliminary_data": data,
        "asked_count": asked + 1,
    }


async def delete_ledger_node(state: LedgerGraphState) -> dict:
    """Delete a ledger with HITL: ask which ledger if unresolved, then require
    an explicit yes/no confirmation (deletion is destructive and irreversible)."""
    lang = lang_of(state)
    data = state.get("preliminary_data") or {}
    user_id = state.get("user_id")
    asked = state.get("asked_count", 0)
    text = (state.get("text") or "").strip().lower()

    if asked > 3:
        return {"reply": tr(lang, "ledger.delete_retry")}

    leds = json.loads(list_ledgers_tool.invoke({"user_id": user_id}))
    if not leds:
        return {"reply": tr(lang, "ledger.no_ledgers")}

    available = ledger_names(leds, lang) or tr(lang, "common.none")
    tgt, reason = _resolve_ledger(leds, data.get("target_name"), data.get("target_currency"))
    confirmed = asked >= 1 and text in _DEL_YES

    # A prior interrupt is pending: interpret the user's answer
    if asked >= 1 and not confirmed:
        if text in _DEL_NO:
            return {"reply": tr(lang, "ledger.delete_cancelled")}
        # target resolved but no explicit yes — keep asking for confirmation
        # (an unresolved target falls through to the identical clarify below)

    if tgt is None:
        if reason == "ambiguous":
            return {"reply": tr(lang, "ledger.delete_ambiguous",
                               name=(data.get("target_name") or "").strip(), available=available)}
        if reason == "not_found":
            return {"reply": tr(lang, "ledger.delete_not_found",
                               name=(data.get("target_name") or data.get("target_currency") or "").strip(),
                               available=available)}
        # no_target — user's answer was probably the ledger name but the
        # classifier failed to merge it; ask explicitly
        return _delete_interrupt(tr(lang, "ledger.delete_ask", available=available), data, asked)

    # Pre-flight counts: transactions block, budgets go with the ledger
    db = SessionLocal()
    try:
        tx_count = db.query(Transaction).filter(Transaction.ledger_id == tgt["id"]).count()
        budget_count = db.query(Budget).filter(Budget.ledger_id == tgt["id"]).count()
        sched_count = db.query(ScheduledTxn).filter(ScheduledTxn.ledger_id == tgt["id"]).count()
    finally:
        db.close()

    if tx_count > 0:
        return {"reply": tr(lang, "ledger.delete_has_txns", name=tgt["name"], n=tx_count)}

    if not confirmed:
        budget_note = tr(lang, "ledger.delete_budget_note", n=budget_count) if budget_count > 0 else ""
        budget_note += tr(lang, "ledger.delete_sched_note", n=sched_count) if sched_count > 0 else ""
        return _delete_interrupt(
            tr(lang, "ledger.delete_confirm", name=tgt["name"], currency=tgt["currency"],
               budget_note=budget_note),
            # store the resolved exact name so resume re-resolves unambiguously
            {**data, "target_name": tgt["name"], "target_currency": tgt["currency"]},
            asked,
        )

    r = json.loads(delete_ledger_tool.invoke({"ledger_id": tgt["id"], "user_id": user_id}))
    if not r.get("ok"):
        return {"reply": tr(lang, "ledger.delete_failed", name=tgt["name"], error=r.get("error"))}

    out = {"reply": tr(lang, "ledger.deleted", name=r["name"], currency=r["currency"])}
    if r.get("budgets_deleted"):
        out["reply"] += tr(lang, "ledger.deleted_budgets_note", n=r["budgets_deleted"])
    if r.get("scheduled_deleted"):
        out["reply"] += tr(lang, "ledger.deleted_sched_note", n=r["scheduled_deleted"])
    if state.get("current_ledger_id") == r["ledger_id"]:
        out.update({"current_ledger_id": None, "current_ledger_name": None, "current_ledger_currency": None})
        out["reply"] += tr(lang, "ledger.was_active")
    return out
