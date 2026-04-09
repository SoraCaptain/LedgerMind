from datetime import date
from decimal import Decimal
from typing import List, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database import get_db
from app.models.account import Account
from app.models.transaction import Transaction
from app.schemas.transaction import TransactionCreate, TransactionRead, TransactionUpdate
from app.services.exchange_rate import get_rate

router = APIRouter(prefix="/transactions", tags=["transactions"])
logger = structlog.get_logger()


def _compute_base_amount(
    original_amount: Decimal,
    currency: str,
    manual_rate: Optional[Decimal],
    base_currency: str,
) -> tuple[Decimal, Decimal]:
    """
    Returns (exchange_rate, base_amount).
    Raises HTTPException(503) if rate cannot be fetched and no manual rate provided.
    """
    if currency == base_currency:
        return Decimal("1.000000"), original_amount

    if manual_rate is not None:
        return manual_rate, original_amount * manual_rate

    fetched = get_rate(currency, base_currency)
    if fetched is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                f"Cannot fetch exchange rate {currency}→{base_currency}. "
                "Provide a manual exchange_rate in the request body."
            ),
        )
    rate = Decimal(str(fetched))
    return rate, original_amount * rate


@router.post("/", response_model=TransactionRead, status_code=status.HTTP_201_CREATED)
def create_transaction(payload: TransactionCreate, db: Session = Depends(get_db)):
    # Validate account exists
    if not db.get(Account, payload.account_id):
        raise HTTPException(status_code=404, detail="Account not found")
    if payload.to_account_id and not db.get(Account, payload.to_account_id):
        raise HTTPException(status_code=404, detail="Destination account not found")

    base_currency = settings.BASE_CURRENCY
    exchange_rate, base_amount = _compute_base_amount(
        payload.original_amount, payload.currency, payload.exchange_rate, base_currency
    )

    tx = Transaction(
        type=payload.type,
        category_id=payload.category_id,
        account_id=payload.account_id,
        to_account_id=payload.to_account_id,
        original_amount=payload.original_amount,
        currency=payload.currency,
        exchange_rate=exchange_rate,
        base_amount=base_amount,
        base_currency=base_currency,
        notes=payload.notes,
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    logger.info(
        "transaction_created",
        tx_id=tx.id,
        type=tx.type,
        amount=str(tx.original_amount),
        currency=tx.currency,
        base_amount=str(tx.base_amount),
    )
    return tx


@router.get("/", response_model=List[TransactionRead])
def list_transactions(
    skip: int = 0,
    limit: int = Query(default=50, le=500),
    account_id: Optional[int] = None,
    category_id: Optional[int] = None,
    currency: Optional[str] = None,
    tx_type: Optional[str] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    db: Session = Depends(get_db),
):
    q = db.query(Transaction)
    if account_id:
        q = q.filter(
            (Transaction.account_id == account_id)
            | (Transaction.to_account_id == account_id)
        )
    if category_id:
        q = q.filter(Transaction.category_id == category_id)
    if currency:
        q = q.filter(Transaction.currency == currency.upper())
    if tx_type:
        q = q.filter(Transaction.type == tx_type)
    if from_date:
        q = q.filter(Transaction.created_at >= from_date)
    if to_date:
        q = q.filter(Transaction.created_at <= to_date)
    return q.order_by(Transaction.created_at.desc()).offset(skip).limit(limit).all()


@router.get("/{tx_id}", response_model=TransactionRead)
def get_transaction(tx_id: int, db: Session = Depends(get_db)):
    tx = db.get(Transaction, tx_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return tx


@router.put("/{tx_id}", response_model=TransactionRead)
def update_transaction(
    tx_id: int, payload: TransactionUpdate, db: Session = Depends(get_db)
):
    tx = db.get(Transaction, tx_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found")

    updates = payload.model_dump(exclude_unset=True)

    # Recalculate base_amount if amount or currency changed
    recalc_fields = {"original_amount", "currency", "exchange_rate"}
    if recalc_fields & updates.keys():
        new_amount = updates.get("original_amount", tx.original_amount)
        new_currency = updates.get("currency", tx.currency)
        new_rate = updates.get("exchange_rate", tx.exchange_rate)
        exchange_rate, base_amount = _compute_base_amount(
            new_amount, new_currency, new_rate, tx.base_currency
        )
        updates["exchange_rate"] = exchange_rate
        updates["base_amount"] = base_amount

    for field, value in updates.items():
        setattr(tx, field, value)

    db.commit()
    db.refresh(tx)
    logger.info("transaction_updated", tx_id=tx_id)
    return tx


@router.delete("/{tx_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_transaction(tx_id: int, db: Session = Depends(get_db)):
    tx = db.get(Transaction, tx_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found")
    db.delete(tx)
    db.commit()
    logger.info("transaction_deleted", tx_id=tx_id)
