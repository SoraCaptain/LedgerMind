"""
Signal Messenger webhook receiver.

signal-cli-rest-api delivers incoming messages as POST requests to this endpoint.
We parse the message text, create a transaction, and send back a reply.

Payload shape (signal-cli-rest-api ≥ v0.57):
{
  "envelope": {
    "source": "+49123456789",
    "dataMessage": {
      "message": "支出 饮食 50 CNY 支付宝",
      ...
    }
  }
}
"""

from typing import Any

import httpx
import structlog
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database import get_db
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.schemas.transaction import TransactionCreate
from app.services.exchange_rate import get_rate
from app.services.signal_parser import (
    format_error_reply,
    format_success_reply,
    parse_transaction_message,
)
from app.routers.transactions import _compute_base_amount

router = APIRouter(prefix="/webhook", tags=["webhook"])
logger = structlog.get_logger()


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
            resp = await client.post(
                f"{settings.SIGNAL_API_URL}/v2/send", json=payload
            )
            resp.raise_for_status()
            logger.info("signal_reply_sent", recipient=recipient)
    except Exception as exc:
        logger.error("signal_reply_failed", error=str(exc), recipient=recipient)


@router.post("/signal")
async def signal_webhook(request: Request, db: Session = Depends(get_db)):
    """
    Receive a Signal message, parse it as a transaction, persist it, and reply.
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

    parsed = parse_transaction_message(text)

    if isinstance(parsed, str):
        # Parsing error
        await _send_signal_reply(sender, format_error_reply(parsed))
        return {"status": "parse_error", "detail": parsed}

    # Resolve account by name
    account = (
        db.query(Account)
        .filter(Account.name == parsed["account"])
        .first()
    )
    if not account:
        error = f"账户 '{parsed['account']}' 未找到. 请先在系统中添加该账户。"
        await _send_signal_reply(sender, format_error_reply(error))
        return {"status": "error", "detail": error}

    # Resolve or auto-create category
    category = (
        db.query(Category)
        .filter(Category.name == parsed["category"])
        .first()
    )
    if not category:
        category = Category(name=parsed["category"], type=parsed["type"])
        db.add(category)
        db.flush()

    # Calculate base amount
    from decimal import Decimal

    try:
        exchange_rate, base_amount = _compute_base_amount(
            Decimal(str(parsed["original_amount"])),
            parsed["currency"],
            None,
            settings.BASE_CURRENCY,
        )
    except Exception as exc:
        error = f"无法获取汇率: {exc}"
        await _send_signal_reply(sender, format_error_reply(error))
        return {"status": "error", "detail": error}

    tx = Transaction(
        type=parsed["type"],
        category_id=category.id,
        account_id=account.id,
        original_amount=Decimal(str(parsed["original_amount"])),
        currency=parsed["currency"],
        exchange_rate=exchange_rate,
        base_amount=base_amount,
        base_currency=settings.BASE_CURRENCY,
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)

    logger.info("signal_transaction_created", tx_id=tx.id, sender=sender)

    reply = format_success_reply(
        parsed["type"],
        parsed["category"],
        parsed["original_amount"],
        parsed["currency"],
        parsed["account"],
    )
    await _send_signal_reply(sender, reply)

    return {"status": "ok", "transaction_id": tx.id}
