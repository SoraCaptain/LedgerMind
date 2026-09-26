"""Ledger lifecycle nodes — create (HITL + default category/account seeds), rename, delete (HITL confirm)."""

import json

from app.agent.graphs.resolvers import _resolve_ledger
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
from app.models.transaction import Transaction
from app.models.user import User


async def create_ledger_node(state: LedgerGraphState) -> dict:
    """Create a new ledger for the user. Uses HITL when name/currency are missing."""
    data = state.get("preliminary_data", {}) or {}
    user_id = state.get("user_id")
    asked = state.get("asked_count", 0)
    name = (data.get("name") or "").strip()
    currency = (data.get("currency") or "").strip().upper()

    # Safety valve: too many retries
    if asked > 3:
        return {"reply": "创建账本需要名称和货币码。请重新说一次，例如「创建账本 日常 HKD」"}

    # HITL round: missing name
    if not name:
        return {
            "pending_interrupt_reason": "好的，告诉我账本名称和货币码，例如「日常 HKD」或「旅行 JPY」",
            "intent": "create_ledger",
            "preliminary_data": data,
            "asked_count": asked + 1,
        }

    # HITL round: invalid currency (must be exactly 3 uppercase letters)
    if len(currency) != 3:
        return {
            "pending_interrupt_reason": f"账本「{name}」用哪种货币？给我3位货币码，例如 HKD / CNY / USD / JPY",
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
            return {"reply": f"账本「{name}」已存在，无需重建。可以用「切换账本 {name}」激活。"}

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
            "reply": f"✅ 账本 [{name}] ({currency}) 已创建，默认分类也已就绪。\n现在可以记账了！比如「支出 饮食 50 {currency} 支付宝」",
            "current_ledger_id": ledger.id,
            "current_ledger_name": name,
            "current_ledger_currency": currency,
        }
    except Exception as e:
        db.rollback()
        return {"reply": f"创建账本失败: {e}"}
    finally:
        db.close()


async def update_ledger_node(state: LedgerGraphState) -> dict:
    """Rename a ledger (currency is immutable). HITL when fields are missing."""
    data = state.get("preliminary_data") or {}
    user_id = state.get("user_id")
    asked = state.get("asked_count", 0)

    if asked > 3:
        return {"reply": "改账本名需要「哪个账本」和「新名字」，例如「把账本 日常 改名为 生活」"}

    target_name = (data.get("target_name") or "").strip()
    new_name = (data.get("new_name") or "").strip()

    if not target_name:
        return {
            "pending_interrupt_reason": "要改哪个账本的名字？",
            "intent": "update_ledger",
            "preliminary_data": data,
            "asked_count": asked + 1,
        }
    if not new_name:
        return {
            "pending_interrupt_reason": f"账本「{target_name}」改成什么名字？",
            "intent": "update_ledger",
            "preliminary_data": data,
            "asked_count": asked + 1,
        }

    leds = json.loads(list_ledgers_tool.invoke({"user_id": user_id}))
    tgt, reason = _resolve_ledger(leds, target_name, None)
    if tgt is None:
        available = "、".join(f"{l['name']}({l['currency']})" for l in leds) or "（无）"
        if reason == "ambiguous":
            return {"reply": f"「{target_name}」匹配到多个账本，请说完整名称。\n可用账本：{available}"}
        return {"reply": f"未找到账本「{target_name}」。\n可用账本：{available}"}

    r = json.loads(update_ledger_tool.invoke({
        "ledger_id": tgt["id"], "name": new_name, "user_id": user_id,
    }))
    if not r.get("ok"):
        return {"reply": f"改名失败: {r.get('error')}"}
    if r.get("unchanged"):
        return {"reply": f"账本「{tgt['name']}」已经是这个名字了。"}
    out = {"reply": f"✅ 账本已改名：{r['old_name']} → {r['name']}"}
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
    data = state.get("preliminary_data") or {}
    user_id = state.get("user_id")
    asked = state.get("asked_count", 0)
    text = (state.get("text") or "").strip().lower()

    if asked > 3:
        return {"reply": "删除账本需要账本名称和确认。请重新发起，例如「删除账本 日常」"}

    leds = json.loads(list_ledgers_tool.invoke({"user_id": user_id}))
    if not leds:
        return {"reply": "你还没有任何账本，无需删除。"}

    available = "、".join(f"{l['name']}({l['currency']})" for l in leds) or "（无）"
    tgt, reason = _resolve_ledger(leds, data.get("target_name"), data.get("target_currency"))
    confirmed = asked >= 1 and text in _DEL_YES

    # A prior interrupt is pending: interpret the user's answer
    if asked >= 1 and not confirmed:
        if text in _DEL_NO:
            return {"reply": "已取消删除账本。"}
        if tgt is None:
            if reason == "ambiguous":
                return {"reply": f"「{(data.get('target_name') or '').strip()}」匹配到多个账本，请说完整名称。\n可用账本：{available}"}
            if reason == "not_found":
                return {"reply": f"未找到账本「{(data.get('target_name') or data.get('target_currency') or '').strip()}」。\n可用账本：{available}"}
            # no_target — user's answer was probably the ledger name but the
            # classifier failed to merge it; ask explicitly
            return _delete_interrupt(f"要删除哪个账本？可用账本：{available}", data, asked)
        # target resolved but no explicit yes — keep asking for confirmation

    if tgt is None:
        if reason == "ambiguous":
            return {"reply": f"「{(data.get('target_name') or '').strip()}」匹配到多个账本，请说完整名称。\n可用账本：{available}"}
        if reason == "not_found":
            return {"reply": f"未找到账本「{(data.get('target_name') or data.get('target_currency') or '').strip()}」。\n可用账本：{available}"}
        return _delete_interrupt(f"要删除哪个账本？可用账本：{available}", data, asked)

    # Pre-flight counts: transactions block, budgets go with the ledger
    db = SessionLocal()
    try:
        tx_count = db.query(Transaction).filter(Transaction.ledger_id == tgt["id"]).count()
        budget_count = db.query(Budget).filter(Budget.ledger_id == tgt["id"]).count()
    finally:
        db.close()

    if tx_count > 0:
        return {"reply": f"❌ 账本 [{tgt['name']}] 还有 {tx_count} 笔交易，删除前请先清空（例如「删除 #ID」）。预算会随账本一起自动删除。"}

    if not confirmed:
        budget_note = f"，将同时删除 {budget_count} 个预算" if budget_count > 0 else ""
        return _delete_interrupt(
            f"确认删除账本 [{tgt['name']}] ({tgt['currency']}){budget_note}吗？此操作不可恢复。回复 yes 确认 / no 取消",
            # store the resolved exact name so resume re-resolves unambiguously
            {**data, "target_name": tgt["name"], "target_currency": tgt["currency"]},
            asked,
        )

    r = json.loads(delete_ledger_tool.invoke({"ledger_id": tgt["id"], "user_id": user_id}))
    if not r.get("ok"):
        return {"reply": f"❌ 无法删除 [{tgt['name']}]：{r.get('error')}"}

    out = {"reply": f"🗑️ 已删除账本 [{r['name']}] ({r['currency']})"}
    if r.get("budgets_deleted"):
        out["reply"] += f"（已顺带删除 {r['budgets_deleted']} 个预算）"
    if state.get("current_ledger_id") == r["ledger_id"]:
        out.update({"current_ledger_id": None, "current_ledger_name": None, "current_ledger_currency": None})
        out["reply"] += "\n（它曾是当前账本，已自动取消激活；请切换或新建账本后再记账）"
    return out
