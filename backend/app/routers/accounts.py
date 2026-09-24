from typing import List

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.account import Account
from app.models.balance_adjustment import BalanceAdjustment
from app.models.transaction import Transaction
from app.schemas.account import AccountCreate, AccountRead, AccountUpdate
from app.schemas.balance_adjustment import BalanceAdjustmentCreate, BalanceAdjustmentRead

router = APIRouter(prefix="/accounts", tags=["accounts"])
logger = structlog.get_logger()


@router.get("/", response_model=List[AccountRead])
def list_accounts(user_id: int = Query(1), skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    return db.query(Account).filter(Account.user_id == user_id).offset(skip).limit(limit).all()


@router.post("/", response_model=AccountRead, status_code=status.HTTP_201_CREATED)
def create_account(payload: AccountCreate, user_id: int = Query(1), db: Session = Depends(get_db)):
    existing = db.query(Account).filter(
        Account.user_id == user_id, Account.name == payload.name
    ).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Account '{payload.name}' already exists",
        )
    account = Account(**payload.model_dump(), user_id=user_id)
    db.add(account)
    db.commit()
    db.refresh(account)
    logger.info("account_created", account_id=account.id, user_id=user_id, name=account.name)
    return account


@router.get("/{account_id}", response_model=AccountRead)
def get_account(account_id: int, user_id: int = Query(1), db: Session = Depends(get_db)):
    account = db.query(Account).filter(Account.id == account_id, Account.user_id == user_id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    return account


@router.put("/{account_id}", response_model=AccountRead)
def update_account(
    account_id: int, payload: AccountUpdate, user_id: int = Query(1), db: Session = Depends(get_db)
):
    account = db.query(Account).filter(Account.id == account_id, Account.user_id == user_id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(account, field, value)
    db.commit()
    db.refresh(account)
    logger.info("account_updated", account_id=account_id)
    return account


@router.delete("/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_account(account_id: int, user_id: int = Query(1), db: Session = Depends(get_db)):
    """Delete an account. Transactions referencing it (payer or transfer
    destination) block deletion with 409; balance adjustments go with it."""
    account = db.query(Account).filter(Account.id == account_id, Account.user_id == user_id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    tx_count = db.query(Transaction).filter(
        (Transaction.account_id == account_id) | (Transaction.to_account_id == account_id)
    ).count()
    if tx_count > 0:
        raise HTTPException(
            status_code=409,
            detail=f"Account still has {tx_count} transaction(s); delete them first.",
        )
    db.query(BalanceAdjustment).filter(
        BalanceAdjustment.account_id == account_id
    ).delete(synchronize_session=False)
    db.delete(account)
    db.commit()
    logger.info("account_deleted", account_id=account_id)


# ── Balance adjustment ────────────────────────────────────────────────────────

@router.post("/{account_id}/adjust-balance", response_model=AccountRead)
def adjust_balance(
    account_id: int,
    payload: BalanceAdjustmentCreate,
    adjusted_by: str = Query(default="manual", description="Who made this adjustment"),
    user_id: int = Query(1),
    db: Session = Depends(get_db),
):
    """Adjust an account's balance with an audit trail record."""
    account = db.query(Account).filter(Account.id == account_id, Account.user_id == user_id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    previous = account.balance
    new = previous + payload.amount

    adjustment = BalanceAdjustment(
        user_id=account.user_id,
        account_id=account_id,
        amount=payload.amount,
        previous_balance=previous,
        new_balance=new,
        reason=payload.reason,
        adjusted_by=adjusted_by,
    )
    db.add(adjustment)
    account.balance = new
    db.commit()
    db.refresh(account)

    logger.info(
        "balance_adjusted",
        account_id=account_id,
        amount=str(payload.amount),
        previous=str(previous),
        new=str(new),
        adjusted_by=adjusted_by,
    )
    return account


@router.get("/{account_id}/adjustments", response_model=List[BalanceAdjustmentRead])
def list_adjustments(
    account_id: int,
    user_id: int = Query(1),
    skip: int = 0,
    limit: int = 50,
    db: Session = Depends(get_db),
):
    """List balance adjustments for an account (scoped to the owner)."""
    account = db.query(Account).filter(Account.id == account_id, Account.user_id == user_id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    return (
        db.query(BalanceAdjustment)
        .filter(BalanceAdjustment.account_id == account_id)
        .order_by(BalanceAdjustment.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
