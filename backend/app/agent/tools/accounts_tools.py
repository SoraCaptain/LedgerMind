"""Account tools."""

import json
from decimal import Decimal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.balance_adjustment import BalanceAdjustment
from app.services.account_balance import current_balance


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


def _normalize_currency(raw: str | None) -> str | None:
    """Validate a 3-letter currency code; return None when missing or malformed."""
    cleaned = (raw or "").strip().upper()
    return cleaned if len(cleaned) == 3 and cleaned.isalpha() else None


def _sess() -> Session:
    return SessionLocal()


@tool
def create_account_tool(name: str, acc_type: str, currency: str | None = None, initial_balance: float = 0.0, notes: str | None = None, user_id: int = 1, config: RunnableConfig | None = None) -> str:
    """Create a new payment account (bank, alipay, wechat, cash, etc.) for a user. Optionally set an initial balance."""
    db = _sess()
    try:
        normalized_currency = _normalize_currency(currency)
        if normalized_currency is None:
            return json.dumps({"error": "currency is required: 3-letter ISO code (e.g. HKD, CNY, USD)"})
        if db.query(Account).filter(Account.user_id == user_id, Account.name == name).first():
            return json.dumps({"error": f"Account '{name}' already exists"})
        acc = Account(
            user_id=user_id,
            name=name, type=_normalize_account_type(acc_type), default_currency=normalized_currency,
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
def list_accounts_tool(user_id: int = 1, config: RunnableConfig | None = None) -> str:
    """List a user's available payment accounts with their current balance
    (opening balance + recorded transactions) in the base currency."""
    db = _sess()
    try:
        accs = db.query(Account).filter(Account.user_id == user_id).all()
        return json.dumps(
            [{"id": a.id, "name": a.name, "type": a.type, "default_currency": a.default_currency,
              "balance": float(current_balance(db, a)), "balance_currency": settings.BASE_CURRENCY}
             for a in accs],
            ensure_ascii=False,
        )
    finally:
        db.close()


@tool
def adjust_account_balance_tool(name: str, amount: float, reason: str | None = None, adjusted_by: str = "agent", user_id: int = 1, config: RunnableConfig | None = None) -> str:
    """Adjust an existing account's balance by a delta (positive=increase, negative=decrease). Writes an audit record."""
    db = _sess()
    try:
        acc = db.query(Account).filter(Account.user_id == user_id, Account.name == name).first()
        if not acc:
            return json.dumps({"error": f"Account '{name}' not found"})
        delta = Decimal(str(amount))
        previous = acc.balance
        new = previous + delta
        db.add(BalanceAdjustment(
            user_id=acc.user_id,
            account_id=acc.id, amount=delta, previous_balance=previous,
            new_balance=new, reason=reason, adjusted_by=adjusted_by,
        ))
        acc.balance = new
        db.commit()
        db.refresh(acc)
        return json.dumps({"ok": True, "account_id": acc.id, "name": acc.name,
                           "previous_balance": float(previous), "new_balance": float(new)})
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()
