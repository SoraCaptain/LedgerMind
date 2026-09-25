"""
Signal Messenger webhook receiver.

Messages are classified by the LLM agent into intents, then routed to the
appropriate handler.

Supported intents:
  record_transaction  – 记账
  create_account      – 新建账户
  query_summary       – 查询收支摘要
  query_transactions  – 查询最近交易
  add_currency        – 添加新货币
  unknown             – 返回帮助信息
"""

from decimal import Decimal
from typing import Any

import httpx
import structlog
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database import get_db
from app.models.account import Account
from app.models.category import Category, CategoryType
from app.models.currency import Currency
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User
from app.services.llm_agent import classify_message
from app.routers.transactions import _compute_base_amount

router = APIRouter(prefix="/webhook", tags=["webhook"])
logger = structlog.get_logger()


def _resolve_user_id(db: Session, sender: str) -> int:
    """Resolve the Signal sender to a user id; fallback to user 1."""
    user = db.query(User).filter(User.phone == sender).first() if sender else None
    return user.id if user else 1


# ── Signal reply helper ────────────────────────────────────────────────────────

async def _send_signal_reply(recipient: str, message: str) -> None:
    """Send a reply via signal-cli-rest-api /v2/send."""
    if not settings.SIGNAL_PHONE_NUMBER:
        logger.warning("signal_reply_skipped", reason="SIGNAL_PHONE_NUMBER not configured")
        return
    payload = {
        "message": message,
        "number": settings.SIGNAL_PHONE_NUMBER,
        "recipients": [recipient],
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{settings.SIGNAL_API_URL}/v2/send", json=payload)
            resp.raise_for_status()
            logger.info("signal_reply_sent", recipient=recipient)
    except Exception as exc:
        logger.error("signal_reply_failed", error=str(exc), recipient=recipient)


# ── Intent handlers ────────────────────────────────────────────────────────────

async def _handle_record_transaction(data: dict, sender: str, db: Session) -> dict:
    tx_type = data.get("type", "expense")
    category_name = data.get("category", "其他")
    amount = float(data.get("amount", 0))
    currency = str(data.get("currency", settings.BASE_CURRENCY)).upper()
    account_name = data.get("account", "")
    to_account_name = data.get("to_account")

    if amount <= 0:
        err = "金额必须大于零"
        await _send_signal_reply(sender, f"❌ {err}")
        return {"status": "error", "detail": err}

    account = db.query(Account).filter(
        Account.user_id == _resolve_user_id(db, sender), Account.name == account_name
    ).first()
    if not account:
        err = f"账户 '{account_name}' 未找到，请先创建账户。\n发送: 新建账户 <名称> <货币> <类型>"
        await _send_signal_reply(sender, f"❌ {err}")
        return {"status": "error", "detail": err}

    to_account = None
    if tx_type == "transfer" and to_account_name:
        to_account = db.query(Account).filter(
            Account.user_id == account.user_id, Account.name == to_account_name
        ).first()
        if not to_account:
            err = f"转入账户 '{to_account_name}' 未找到"
            await _send_signal_reply(sender, f"❌ {err}")
            return {"status": "error", "detail": err}

    tx_user_id = account.user_id

    # transactions.ledger_id is NOT NULL — resolve the user's active ledger
    # (the legacy fallback path predates the per-ledger model).
    ledger = None
    u = db.get(User, tx_user_id)
    if u and u.last_ledger_id:
        ledger = db.get(Ledger, u.last_ledger_id)
    if ledger is None:
        ledger = db.query(Ledger).filter(Ledger.owner_id == tx_user_id).first()
    if ledger is None:
        err = "还没有账本，请先创建账本后再记账"
        await _send_signal_reply(sender, f"❌ {err}")
        return {"status": "error", "detail": err}

    category = db.query(Category).filter(
        Category.user_id == tx_user_id, Category.name == category_name
    ).first()
    if not category:
        cat_type = CategoryType.expense if tx_type == "expense" else (
            CategoryType.income if tx_type == "income" else CategoryType.transfer
        )
        category = Category(user_id=tx_user_id, name=category_name, type=cat_type)
        db.add(category)
        db.flush()

    try:
        exchange_rate, base_amount = _compute_base_amount(
            Decimal(str(amount)), currency, None, settings.BASE_CURRENCY
        )
    except Exception as exc:
        err = f"无法获取汇率: {exc}"
        await _send_signal_reply(sender, f"❌ {err}")
        return {"status": "error", "detail": err}

    tx = Transaction(
        type=tx_type,
        user_id=tx_user_id,
        ledger_id=ledger.id,
        category_id=category.id,
        account_id=account.id,
        to_account_id=to_account.id if to_account else None,
        original_amount=Decimal(str(amount)),
        currency=currency,
        exchange_rate=exchange_rate,
        base_amount=base_amount,
        base_currency=settings.BASE_CURRENCY,
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    logger.info("signal_transaction_created", tx_id=tx.id, sender=sender)

    type_emoji = {"expense": "💸", "income": "💰", "transfer": "🔄"}.get(tx_type, "📝")
    reply = (
        f"✅ 记账成功！\n"
        f"{type_emoji} {tx_type} · {category_name}\n"
        f"💵 {amount:,.2f} {currency}"
        + (f" → {float(base_amount):,.2f} {settings.BASE_CURRENCY}" if currency != settings.BASE_CURRENCY else "")
        + f"\n🏦 {account_name}"
        + (f" → {to_account_name}" if to_account_name else "")
        + f"\n#ID{tx.id}"
    )
    await _send_signal_reply(sender, reply)
    return {"status": "ok", "transaction_id": tx.id}


async def _handle_create_account(data: dict, sender: str, db: Session) -> dict:
    name = data.get("name", "").strip()
    acc_type = data.get("type", "bank")
    currency = str(data.get("currency", settings.BASE_CURRENCY)).upper()
    notes = data.get("notes")

    if not name:
        err = "账户名称不能为空"
        await _send_signal_reply(sender, f"❌ {err}")
        return {"status": "error", "detail": err}

    uid = _resolve_user_id(db, sender)
    existing = db.query(Account).filter(Account.user_id == uid, Account.name == name).first()
    if existing:
        await _send_signal_reply(sender, f"ℹ️ 账户 '{name}' 已存在 (ID: {existing.id})")
        return {"status": "exists"}

    acc = Account(user_id=uid, name=name, type=acc_type, default_currency=currency, notes=notes)
    db.add(acc)
    db.commit()
    db.refresh(acc)
    logger.info("signal_account_created", acc_id=acc.id, name=name, sender=sender)

    reply = f"✅ 账户创建成功！\n🏦 {name}\n💱 {currency} | {acc_type}\n#ID{acc.id}"
    await _send_signal_reply(sender, reply)
    return {"status": "ok", "account_id": acc.id}


async def _handle_query_summary(data: dict, sender: str, db: Session) -> dict:
    from datetime import datetime, timedelta

    period = data.get("period", "month")
    now = datetime.utcnow()
    if period == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "week":
        start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "month":
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elif period == "year":
        start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        start = None

    q = db.query(Transaction).filter(
        Transaction.user_id == _resolve_user_id(db, sender)
    )
    if start:
        q = q.filter(Transaction.created_at >= start)
    txs = q.all()

    income = sum(float(t.base_amount) for t in txs if t.type == "income")
    expense = sum(float(t.base_amount) for t in txs if t.type == "expense")
    net = income - expense
    labels = {"today": "今日", "week": "本周", "month": "本月", "year": "今年", "all": "全部"}

    reply = (
        f"📊 {labels.get(period, period)}账单摘要\n"
        f"💰 收入: {income:,.2f} {settings.BASE_CURRENCY}\n"
        f"💸 支出: {expense:,.2f} {settings.BASE_CURRENCY}\n"
        f"📈 净额: {net:+,.2f} {settings.BASE_CURRENCY}\n"
        f"📝 共 {len(txs)} 笔交易"
    )
    await _send_signal_reply(sender, reply)
    return {"status": "ok"}


async def _handle_query_transactions(data: dict, sender: str, db: Session) -> dict:
    limit = min(int(data.get("limit", 10)), 20)
    tx_type = data.get("type")
    account_name = data.get("account")

    q = db.query(Transaction).order_by(Transaction.created_at.desc())
    q = q.filter(Transaction.user_id == _resolve_user_id(db, sender))
    if tx_type:
        q = q.filter(Transaction.type == tx_type)
    if account_name:
        acc = db.query(Account).filter(
            Account.user_id == _resolve_user_id(db, sender), Account.name == account_name
        ).first()
        if acc:
            q = q.filter(Transaction.account_id == acc.id)

    txs = q.limit(limit).all()
    if not txs:
        await _send_signal_reply(sender, "📭 没有找到符合条件的交易记录")
        return {"status": "ok", "count": 0}

    lines = [f"📋 最近 {len(txs)} 笔交易："]
    for t in txs:
        emoji = {"expense": "💸", "income": "💰", "transfer": "🔄"}.get(t.type, "📝")
        date_str = t.created_at.strftime("%m-%d")
        lines.append(f"{emoji} {date_str} {float(t.original_amount):,.2f}{t.currency} #{t.id}")

    await _send_signal_reply(sender, "\n".join(lines))
    return {"status": "ok", "count": len(txs)}


async def _handle_add_currency(data: dict, sender: str, db: Session) -> dict:
    code = str(data.get("code", "")).strip().upper()
    name = str(data.get("name", "")).strip()

    if len(code) != 3 or not code.isalpha():
        err = f"货币代码格式错误: '{code}'，需要3位字母如 EUR"
        await _send_signal_reply(sender, f"❌ {err}")
        return {"status": "error", "detail": err}

    existing = db.query(Currency).filter(Currency.code == code).first()
    if existing:
        await _send_signal_reply(sender, f"ℹ️ 货币 {code} ({existing.name}) 已存在")
        return {"status": "exists"}

    obj = Currency(code=code, name=name or code)
    db.add(obj)
    db.commit()
    db.refresh(obj)
    logger.info("signal_currency_added", code=code, name=name, sender=sender)

    await _send_signal_reply(sender, f"✅ 货币已添加: {code} ({name})")
    return {"status": "ok", "code": code}


def _help_message() -> str:
    return (
        "🤖 LedgerMind 记账助手\n\n"
        "📝 记账:\n"
        "  支出 饮食 50 HKD 支付宝\n"
        "  收入 工资 10000 HKD 汇丰银行\n"
        "  转账 500 HKD 支付宝 汇丰\n\n"
        "🏦 新建账户:\n"
        "  新建账户 汇丰银行 HKD 银行卡\n\n"
        "📊 查询:\n"
        "  本月花了多少钱\n"
        "  最近10笔交易\n\n"
        "💱 添加货币:\n"
        "  添加货币 EUR 欧元"
    )


# ── Main webhook endpoint ──────────────────────────────────────────────────────

@router.post("/signal")
async def signal_webhook(request: Request, db: Session = Depends(get_db)):
    """
    Receive a Signal message, route via agent graph, reply.
    Falls back to legacy classify_message + switch if agent is unavailable.
    Always returns 200 so signal-cli-rest-api does not retry.
    """
    try:
        body: dict[str, Any] = await request.json()
    except Exception:
        return {"status": "error", "detail": "Invalid JSON body"}

    envelope = body.get("envelope", {})
    sender = envelope.get("source", "")
    data_message = envelope.get("dataMessage", {})
    text = data_message.get("message", "").strip()

    if not text:
        logger.debug("signal_webhook_empty_message", sender=sender)
        return {"status": "ignored", "detail": "Empty message"}

    logger.info("signal_message_received", sender=sender, text=text)

    # ── Primary path: agent graph ──
    try:
        from app.agent.runtime import agent_runtime
        if agent_runtime.app is not None:
            result = await agent_runtime.chat(text=text, sender=sender)
            reply_text = result.get("reply", "")
            await _send_signal_reply(sender, reply_text)
            return {"status": "ok", "intent": result.get("intent"), "via": "agent_graph"}
    except Exception as exc:
        logger.warning("agent_graph_failed", error=str(exc), sender=sender)

    # ── Fallback: legacy classify_message path ──
    classified = classify_message(
        text, settings.LLM_API_URL, model=settings.LLM_MODEL, api_key=settings.LLM_API_KEY
    )
    intent = classified.get("intent", "unknown")
    data = classified.get("data", {})
    logger.info("signal_intent_classified", intent=intent, sender=sender)

    if intent == "record_transaction":
        return await _handle_record_transaction(data, sender, db)
    elif intent == "create_account":
        return await _handle_create_account(data, sender, db)
    elif intent == "query_summary":
        return await _handle_query_summary(data, sender, db)
    elif intent == "query_transactions":
        return await _handle_query_transactions(data, sender, db)
    elif intent == "add_currency":
        return await _handle_add_currency(data, sender, db)
    else:
        reason = data.get("message", "")
        logger.info("signal_intent_unknown", reason=reason, sender=sender)
        await _send_signal_reply(sender, _help_message())
        return {"status": "unknown", "detail": reason}
