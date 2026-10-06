from typing import List

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.database import get_db
from app.models.currency import Currency
from app.models.user import User
from app.services.exchange_rate import get_rate
from app.schemas.currency import CurrencyCreate, CurrencyRead

router = APIRouter(prefix="/currencies", tags=["currencies"])
logger = structlog.get_logger()


@router.get("/", response_model=List[CurrencyRead])
def list_currencies(db: Session = Depends(get_db)):
    """Return all supported currencies ordered by ID (insertion order = priority)."""
    return db.query(Currency).order_by(Currency.id).all()


@router.get("/rate")
def exchange_rate(
    from_currency: str = Query(..., min_length=3, max_length=3),
    to_currency: str = Query(..., min_length=3, max_length=3),
    date: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
):
    """Exchange rate (1 from_currency = N to_currency), 1h-cached.
    Serves the edit dialog's auto-rate / converted-amount preview.
    With `date`, the rate of that day (ECB reference via frankfurter) — a
    backdated txn previews at its own day's rate; a dated miss falls back
    to live and reports date=null. The echoed date is the REQUESTED day:
    weekend/holiday requests resolve to the last published reference.
    503 when neither serves the pair."""
    rate = get_rate(from_currency.upper(), to_currency.upper(), date)
    used = date
    if rate is None and date:
        rate = get_rate(from_currency.upper(), to_currency.upper())
        used = None
    if rate is None:
        raise HTTPException(status_code=503, detail=f"无法获取汇率 {from_currency}→{to_currency}")
    return {"from": from_currency.upper(), "to": to_currency.upper(), "rate": rate, "date": used}


@router.post("/", response_model=CurrencyRead, status_code=201)
def add_currency(payload: CurrencyCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Add a new currency (authenticated). Returns 409 if the code already exists."""
    existing = db.query(Currency).filter(Currency.code == payload.code).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"货币 '{payload.code}' 已存在")
    obj = Currency(code=payload.code, name=payload.name)
    db.add(obj)
    db.commit()
    db.refresh(obj)
    logger.info("currency_added", code=payload.code, name=payload.name)
    return obj


@router.delete("/{code}", status_code=204)
def delete_currency(code: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Remove a currency by its 3-letter code (authenticated)."""
    code = code.upper()
    obj = db.query(Currency).filter(Currency.code == code).first()
    if not obj:
        raise HTTPException(status_code=404, detail=f"货币 '{code}' 不存在")
    db.delete(obj)
    db.commit()
    logger.info("currency_deleted", code=code)
