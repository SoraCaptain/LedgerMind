"""Account tools."""

import json
from decimal import Decimal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.account import Account, AccountType


# LLM may output informal type names; map them to valid enum values
_TYPE_SYNONYMS: dict[str, str] = {
    "card": "credit_card",
    "credit": "credit_card",
    "debit": "debit_card",
    "savings": "savings_card",
    "invest": "investment",
    "saving": "savings_card",
    "储蓄卡": "savings_card",
    "信用卡": "credit_card",
    "借记卡": "debit_card",
    "投资": "investment",
    "支付寶": "alipay",
}


def _normalize_account_type(raw: str) -> str:
    """Normalize an LLM-generated account type to a valid enum value."""
    cleaned = raw.strip().lower()
    if cleaned in _TYPE_SYNONYMS:
        return _TYPE_SYNONYMS[cleaned]
    # Check if it's already a valid enum value
    if cleaned in AccountType.__members__:
        return cleaned
    return cleaned  # will be rejected by SQLAlchemy with a clear error


def _normalize_currency(raw: str | None) -> str:
    """Validate a currency code; fall back to HKD when missing or malformed."""
    cleaned = (raw or "").strip().upper()
    return cleaned if len(cleaned) == 3 and cleaned.isalpha() else "HKD"


def _sess() -> Session:
    return SessionLocal()


@tool
def create_account_tool(name: str, acc_type: str, currency: str = "HKD", initial_balance: float = 0.0, notes: str | None = None, config: RunnableConfig | None = None) -> str:
    """Create a new payment account (bank, alipay, wechat, cash, etc.). Optionally set an initial balance."""
    db = _sess()
    try:
        if db.query(Account).filter(Account.name == name).first():
            return json.dumps({"error": f"Account '{name}' already exists"})
        acc = Account(
            name=name, type=_normalize_account_type(acc_type), default_currency=_normalize_currency(currency),
            balance=Decimal(str(initial_balance)), notes=notes,
        )
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return json.dumps({"ok": True, "account_id": acc.id, "name": acc.name, "balance": float(acc.balance)})
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def list_accounts_tool(config: RunnableConfig | None = None) -> str:
    """List all available payment accounts."""
    db = _sess()
    try:
        accs = db.query(Account).all()
        return json.dumps(
            [{"id": a.id, "name": a.name, "type": a.type, "default_currency": a.default_currency, "balance": float(a.balance)}
             for a in accs],
            ensure_ascii=False,
        )
    finally:
        db.close()
