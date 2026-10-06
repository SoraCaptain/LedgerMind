"""Analysis tools — read-only aggregations over transaction history.

Unlike the CRUD tools these never mutate state; Phase 2's analyst node will
bind this set to the LLM, so every addition here must stay read-only."""

import json
from datetime import timedelta

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.transaction import Transaction
from app.services.suggestions import strong_suggestion, suggest_category

# A double-send lands seconds after its twin; anything at least this many
# minutes apart is independent spending (morning/evening commute at the same
# fare) and must not be reported
_DUPLICATE_WINDOW_MIN = 5


def _sess() -> Session:
    return SessionLocal()


@tool
def find_duplicates_tool(
    tx_id: int, user_id: int | None = None, config: RunnableConfig | None = None
) -> str:
    """Check whether a transaction is a probable double-send duplicate.

    High confidence only: same user, ledger, type, amount and currency, and
    byte-identical title/merchant, created within a few minutes of the given
    transaction. Same-day look-alikes hours apart are NOT reported — repeated
    fixed-price spending (commute, coffee) is the norm, not an anomaly.

    Args:
        tx_id: The transaction to check (usually the one just recorded).
        user_id: Owner scope; a mismatched owner is reported as not found.

    Returns:
        JSON {"duplicates": [{"tx_id", "created_at", "title"}]}, most recent first.
    """
    db = _sess()
    try:
        tx = db.get(Transaction, tx_id)
        if tx is None or (user_id is not None and tx.user_id != user_id):
            return json.dumps({"error": f"Transaction #{tx_id} not found"})
        rows = (
            db.query(Transaction)
            .filter(
                Transaction.user_id == tx.user_id,
                Transaction.id != tx.id,
                Transaction.type == tx.type,
                Transaction.currency == tx.currency,
                Transaction.original_amount == tx.original_amount,
                Transaction.account_id == tx.account_id,
                Transaction.created_at >= tx.created_at - timedelta(minutes=_DUPLICATE_WINDOW_MIN),
                Transaction.created_at <= tx.created_at,
            )
            .order_by(Transaction.created_at.desc(), Transaction.id.desc())
            .all()
        )
        duplicates = [
            {"tx_id": t.id, "created_at": t.created_at.isoformat(), "title": t.title}
            for t in rows
            if t.ledger_id == tx.ledger_id
            and (t.title or "").strip() == (tx.title or "").strip()
            and (t.merchant or "").strip() == (tx.merchant or "").strip()
        ]
        return json.dumps({"duplicates": duplicates}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def suggest_category_tool(
    user_id: int,
    ledger_id: int | None = None,
    title: str | None = None,
    merchant: str | None = None,
    top_n: int = 3,
    config: RunnableConfig | None = None,
) -> str:
    """Predict the category for a pending transaction from the user's own history.

    Ranks categories by occurrence count among the ledger's recent expense
    transactions whose title or merchant case-insensitively equals the given
    one. "strong": true marks a clear high-frequency winner safe to auto-fill.

    Args:
        user_id: The user whose history to use.
        ledger_id: Scope suggestions to this ledger; None uses all ledgers.
        title: Pending transaction's title.
        merchant: Pending transaction's merchant.
        top_n: Maximum number of suggestions.

    Returns:
        JSON {"suggestions": [{"category", "count"}], "strong": bool}.
    """
    db = _sess()
    try:
        ranked = suggest_category(db, user_id, ledger_id, title, merchant, top_n)
        return json.dumps(
            {
                "suggestions": [{"category": name, "count": count} for _id, name, count in ranked],
                "strong": strong_suggestion(ranked),
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return json.dumps({"error": str(e)})
    finally:
        db.close()
