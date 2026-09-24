"""Ledger tools — create, list, active, switch, update."""

import json

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.budget import Budget, BudgetAlert
from app.models.ledger import Ledger
from app.models.transaction import Transaction
from app.models.user import User


def _sess() -> Session:
    return SessionLocal()


@tool
def create_ledger_tool(name: str, currency: str, user_id: int, config: RunnableConfig | None = None) -> str:
    """
    Create a new ledger for the specified user. Each ledger has one immutable currency.
    If this is the user's first ledger, it will be auto-set as the active ledger.
    """
    db = _sess()
    try:
        existing = db.query(Ledger).filter(Ledger.owner_id == user_id, Ledger.name == name).first()
        if existing:
            return json.dumps({"error": f"Ledger '{name}' already exists"})

        ledger = Ledger(owner_id=user_id, name=name, currency=currency.upper())
        db.add(ledger)
        db.flush()

        user = db.get(User, user_id)
        if user and user.last_ledger_id is None:
            user.last_ledger_id = ledger.id
            db.add(user)

        db.commit()
        db.refresh(ledger)
        return json.dumps({"ok": True, "ledger_id": ledger.id, "name": ledger.name, "currency": ledger.currency})
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def list_ledgers_tool(user_id: int, config: RunnableConfig | None = None) -> str:
    """List all ledgers owned by a user."""
    db = _sess()
    try:
        ledgers = db.query(Ledger).filter(Ledger.owner_id == user_id).all()
        result = [{"id": l.id, "name": l.name, "currency": l.currency} for l in ledgers]
        return json.dumps(result, ensure_ascii=False)
    finally:
        db.close()


@tool
def get_active_ledger_tool(user_id: int, config: RunnableConfig | None = None) -> str:
    """Get the user's currently active ledger."""
    db = _sess()
    try:
        user = db.get(User, user_id)
        if not user or not user.last_ledger_id:
            return json.dumps({"error": "No active ledger"})
        ledger = db.get(Ledger, user.last_ledger_id)
        if not ledger:
            return json.dumps({"error": "Active ledger not found"})
        return json.dumps({"ledger_id": ledger.id, "name": ledger.name, "currency": ledger.currency})
    finally:
        db.close()


@tool
def switch_ledger_tool(ledger_id: int, user_id: int, config: RunnableConfig | None = None) -> str:
    """Switch the user's active ledger to a different one."""
    db = _sess()
    try:
        user = db.get(User, user_id)
        if not user:
            return json.dumps({"error": "User not found"})
        ledger = db.get(Ledger, ledger_id)
        if not ledger or ledger.owner_id != user_id:
            return json.dumps({"error": "Ledger not found"})
        user.last_ledger_id = ledger_id
        db.commit()
        return json.dumps({"ok": True, "ledger_id": ledger_id, "name": ledger.name, "currency": ledger.currency})
    finally:
        db.close()


@tool
def update_ledger_tool(ledger_id: int, name: str, user_id: int, config: RunnableConfig | None = None) -> str:
    """Rename a ledger. Ledger currency is immutable — only the name changes."""
    db = _sess()
    try:
        ledger = db.get(Ledger, ledger_id)
        if not ledger or ledger.owner_id != user_id:
            return json.dumps({"error": "Ledger not found"})
        new_name = (name or "").strip()
        if not new_name:
            return json.dumps({"error": "Ledger name cannot be empty"})
        if new_name == ledger.name:
            return json.dumps({"ok": True, "ledger_id": ledger.id, "name": ledger.name, "unchanged": True})
        dup = db.query(Ledger).filter(
            Ledger.owner_id == user_id, Ledger.name == new_name, Ledger.id != ledger.id
        ).first()
        if dup:
            return json.dumps({"error": f"Ledger '{new_name}' already exists"})
        old_name = ledger.name
        ledger.name = new_name
        db.commit()
        db.refresh(ledger)
        return json.dumps({"ok": True, "ledger_id": ledger.id, "name": ledger.name, "old_name": old_name})
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def delete_ledger_tool(ledger_id: int, user_id: int, config: RunnableConfig | None = None) -> str:
    """Delete a ledger. Transactions still block (delete them first); the
    ledger's budgets and budget alerts are cascade-deleted in the same tx.
    If it was the user's active ledger, the active-ledger pointer is unset."""
    db = _sess()
    try:
        ledger = db.get(Ledger, ledger_id)
        if not ledger or ledger.owner_id != user_id:
            return json.dumps({"error": "Ledger not found"})

        tx_count = db.query(Transaction).filter(Transaction.ledger_id == ledger_id).count()
        if tx_count > 0:
            return json.dumps({
                "error": f"Ledger still has {tx_count} transaction(s); delete them first.",
                "tx_count": tx_count,
            })

        # Budgets/alerts are ledger-scoped config — meaningless without the
        # ledger, so they go with it (same transaction, atomic).
        alerts_deleted = db.query(BudgetAlert).filter(
            BudgetAlert.ledger_id == ledger_id
        ).delete(synchronize_session=False)
        budgets_deleted = db.query(Budget).filter(
            Budget.ledger_id == ledger_id
        ).delete(synchronize_session=False)

        user = db.get(User, user_id)
        was_active = bool(user and user.last_ledger_id == ledger_id)
        if user and was_active:
            user.last_ledger_id = None
            db.add(user)

        name, currency = ledger.name, ledger.currency
        db.delete(ledger)
        db.commit()
        return json.dumps({
            "ok": True, "ledger_id": ledger_id, "name": name,
            "currency": currency, "was_active": was_active,
            "budgets_deleted": budgets_deleted, "alerts_deleted": alerts_deleted,
        })
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()
