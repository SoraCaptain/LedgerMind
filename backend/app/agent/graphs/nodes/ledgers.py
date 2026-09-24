"""Ledger lifecycle nodes — create (HITL + default category/account seeds) and rename."""

import json

from app.agent.graphs.resolvers import _resolve_ledger
from app.agent.state import LedgerGraphState
from app.agent.tools.ledgers_tools import list_ledgers_tool, update_ledger_tool
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.category import Category, CategoryType
from app.models.ledger import Ledger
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

        # Seed default accounts on the user's first ledger — only if they have none
        if not db.query(Account).filter(Account.user_id == user_id).first():
            db.add_all([
                Account(user_id=user_id, name="支付宝", type=AccountType.alipay, default_currency=currency),
                Account(user_id=user_id, name="微信", type=AccountType.wechat, default_currency=currency),
                Account(user_id=user_id, name="现金", type=AccountType.cash, default_currency=currency),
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
