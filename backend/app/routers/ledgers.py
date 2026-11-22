"""Ledgers — per-user ledger CRUD + active switching."""

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.database import get_db
from app.models.budget import Budget, BudgetAlert
from app.models.ledger import Ledger
from app.models.scheduled_txn import ScheduledTxn
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.ledger import LedgerCreate, LedgerRead, LedgerSwitch, LedgerUpdate

router = APIRouter(prefix="/ledgers", tags=["ledgers"])
logger = structlog.get_logger()


# ── helpers ────────────────────────────────────────────────────────────────────

def _validate_currency_immutable(existing: Ledger, new_currency: str | None) -> None:
    """Ledger currency is immutable after creation."""
    if new_currency is not None and new_currency.upper() != existing.currency:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Ledger currency is immutable: '{existing.currency}' → '{new_currency}' not allowed.",
        )


# ── endpoints ──────────────────────────────────────────────────────────────────

@router.get("/", response_model=list[LedgerRead])
def list_ledgers(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all ledgers owned by the current user."""
    return db.query(Ledger).filter(Ledger.owner_id == user.id).all()


@router.get("/active", response_model=LedgerRead)
def get_active_ledger(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get the user's currently active ledger (via users.last_ledger_id)."""
    user_id = user.id
    user = db.get(User, user_id)
    if not user or not user.last_ledger_id:
        raise HTTPException(status_code=404, detail="No active ledger. Please create one first.")
    ledger = db.get(Ledger, user.last_ledger_id)
    if not ledger or ledger.owner_id != user_id:
        raise HTTPException(status_code=404, detail="Active ledger not found.")
    return ledger


@router.post("/", response_model=LedgerRead, status_code=status.HTTP_201_CREATED)
def create_ledger(
    payload: LedgerCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new ledger. On first ledger, auto-set as active."""
    user_id = user.id
    # Check for duplicate name
    existing = (
        db.query(Ledger)
        .filter(Ledger.owner_id == user_id, Ledger.name == payload.name)
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Ledger '{payload.name}' already exists for this user.",
        )

    ledger = Ledger(
        owner_id=user_id,
        name=payload.name,
        currency=payload.currency.upper(),
    )
    db.add(ledger)
    db.flush()

    # Auto-activate if this is the user's first ledger
    user = db.get(User, user_id)
    if user and user.last_ledger_id is None:
        user.last_ledger_id = ledger.id
        db.add(user)

    db.commit()
    db.refresh(ledger)
    logger.info("ledger_created", ledger_id=ledger.id, owner_id=user_id, name=ledger.name)
    return ledger


@router.put("/{ledger_id}", response_model=LedgerRead)
def update_ledger(
    ledger_id: int,
    payload: LedgerUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update ledger name only. Currency is immutable."""
    user_id = user.id
    ledger = db.get(Ledger, ledger_id)
    if not ledger or ledger.owner_id != user_id:
        raise HTTPException(status_code=404, detail="Ledger not found")

    _validate_currency_immutable(ledger, payload.currency)

    name = payload.name.strip()
    if not name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Ledger name must not be empty.",
        )

    duplicate = (
        db.query(Ledger)
        .filter(
            Ledger.owner_id == user_id,
            Ledger.name == name,
            Ledger.id != ledger_id,
        )
        .first()
    )
    if duplicate:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Ledger '{name}' already exists for this user.",
        )

    ledger.name = name
    db.commit()
    db.refresh(ledger)
    logger.info("ledger_updated", ledger_id=ledger_id, name=ledger.name)
    return ledger


@router.delete("/{ledger_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_ledger(
    ledger_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a ledger. Transactions still block (delete them first);
    the ledger's budgets and budget alerts are cascade-deleted in the same tx.
    Same semantics as the agent's delete_ledger_tool."""
    user_id = user.id
    ledger = db.get(Ledger, ledger_id)
    if not ledger or ledger.owner_id != user_id:
        raise HTTPException(status_code=404, detail="Ledger not found")

    tx_count = db.query(Transaction).filter(Transaction.ledger_id == ledger_id).count()
    if tx_count > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Ledger still has {tx_count} transaction(s); delete them first.",
        )

    # Budgets/alerts are ledger-scoped config — meaningless without the
    # ledger, so they go with it (same transaction, atomic).
    db.query(BudgetAlert).filter(BudgetAlert.ledger_id == ledger_id).delete(synchronize_session=False)
    db.query(Budget).filter(Budget.ledger_id == ledger_id).delete(synchronize_session=False)
    db.query(ScheduledTxn).filter(ScheduledTxn.ledger_id == ledger_id).delete(synchronize_session=False)

    # Unset user's active ledger if this was the active one
    user = db.get(User, ledger.owner_id)
    if user and user.last_ledger_id == ledger_id:
        user.last_ledger_id = None
        db.add(user)
    db.delete(ledger)
    db.commit()
    logger.info("ledger_deleted", ledger_id=ledger_id)


@router.post("/switch", response_model=LedgerRead)
def switch_ledger(
    body: LedgerSwitch,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Switch the active ledger for a user."""
    user_id = user.id
    ledger = db.get(Ledger, body.ledger_id)
    if not ledger or ledger.owner_id != user_id:
        raise HTTPException(status_code=404, detail="Ledger not found or not owned by user.")

    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    user.last_ledger_id = ledger.id
    db.commit()
    db.refresh(ledger)
    logger.info("ledger_switched", user_id=user_id, ledger_id=ledger.id)
    return ledger
