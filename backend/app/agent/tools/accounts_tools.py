"""Account tools."""

import json

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.account import Account


def _sess() -> Session:
    return SessionLocal()


@tool
def create_account_tool(name: str, acc_type: str, currency: str = "HKD", notes: str | None = None, config: RunnableConfig | None = None) -> str:
    """Create a new payment account (bank, alipay, wechat, cash, etc.)."""
    db = _sess()
    try:
        if db.query(Account).filter(Account.name == name).first():
            return json.dumps({"error": f"Account '{name}' already exists"})
        acc = Account(name=name, type=acc_type, default_currency=currency.upper(), notes=notes)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return json.dumps({"ok": True, "account_id": acc.id, "name": acc.name})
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
        return json.dumps([{"id": a.id, "name": a.name, "type": a.type, "default_currency": a.default_currency} for a in accs], ensure_ascii=False)
    finally:
        db.close()
