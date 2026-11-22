"""Scheduled (recurring) txn rules — CRUD.

next_due is always server-derived from start_date (the anchor); clients never
supply it. All id references (account/ledger/category) are ownership-checked —
a foreign id 404s rather than resolving.
"""

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.database import get_db
from app.models.account import Account
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.scheduled_txn import ScheduledTxn
from app.models.user import User
from app.schemas.scheduled import ScheduledCreate, ScheduledRead, ScheduledUpdate
from app.services.scheduled_txn import compute_next_due, local_today

router = APIRouter(prefix="/scheduled", tags=["scheduled"])
logger = structlog.get_logger()

# fields a partial PUT may never null out (model columns are NOT NULL —
# an explicit null must 422 at the boundary, not 500 at the setattr)
_NON_NULLABLE = ("type", "amount", "currency", "frequency", "account_id",
                 "ledger_id", "start_date")


def _read_dto(rule: ScheduledTxn, db: Session) -> ScheduledRead:
    dto = ScheduledRead.model_validate(rule)
    dto.account_name = db.get(Account, rule.account_id).name if rule.account_id else None
    if rule.ledger_id:
        led = db.get(Ledger, rule.ledger_id)
        dto.ledger_name = led.name if led else None
    if rule.category_id:
        cat = db.get(Category, rule.category_id)
        dto.category_name = cat.name if cat else None
    return dto


def _derive_next_due(start, frequency: str):
    """Anchor-derived next_due; 422 (not 500) on an anchor older than the
    scheduler's scan bound (a daily anchor years back can never catch up)."""
    try:
        return compute_next_due(start, frequency, local_today())
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="start_date too far in the past for this frequency; pick a more recent anchor",
        ) from exc


def _owned_account(db: Session, account_id: int, user_id: int) -> Account:
    acc = db.get(Account, account_id)
    if not acc or acc.user_id != user_id:
        raise HTTPException(status_code=404, detail="Account not found")
    return acc


def _owned_ledger(db: Session, ledger_id: int, user_id: int) -> Ledger:
    led = db.get(Ledger, ledger_id)
    if not led or led.owner_id != user_id:
        raise HTTPException(status_code=404, detail="Ledger not found or not owned by user.")
    return led


def _owned_category(db: Session, category_id: int, user_id: int) -> Category:
    cat = db.get(Category, category_id)
    if not cat or cat.user_id != user_id:
        raise HTTPException(status_code=404, detail="Category not found")
    return cat


@router.get("/", response_model=list[ScheduledRead])
def list_scheduled(
    user: User = Depends(get_current_user),
    ledger_id: int | None = None,
    db: Session = Depends(get_db),
):
    q = db.query(ScheduledTxn).filter(ScheduledTxn.user_id == user.id)
    if ledger_id is not None:
        q = q.filter(ScheduledTxn.ledger_id == ledger_id)
    rules = q.order_by(ScheduledTxn.next_due.asc(), ScheduledTxn.id.asc()).all()
    return [_read_dto(r, db) for r in rules]


@router.post("/", response_model=ScheduledRead, status_code=status.HTTP_201_CREATED)
def create_scheduled(
    payload: ScheduledCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _owned_account(db, payload.account_id, user.id)
    _owned_ledger(db, payload.ledger_id, user.id)
    if payload.category_id is not None:
        _owned_category(db, payload.category_id, user.id)
    start = payload.start_date or local_today()
    rule = ScheduledTxn(
        user_id=user.id,
        ledger_id=payload.ledger_id,
        account_id=payload.account_id,
        category_id=payload.category_id,
        type=payload.type,
        title=payload.title,
        frequency=payload.frequency,
        amount=payload.amount,
        currency=payload.currency,
        start_date=start,
        next_due=_derive_next_due(start, payload.frequency),
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    logger.info("scheduled_created", rule_id=rule.id, user_id=user.id,
                frequency=rule.frequency, next_due=str(rule.next_due))
    return _read_dto(rule, db)


@router.put("/{rule_id}", response_model=ScheduledRead)
def update_scheduled(
    rule_id: int,
    payload: ScheduledUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rule = db.get(ScheduledTxn, rule_id)
    if not rule or rule.user_id != user.id:
        raise HTTPException(status_code=404, detail="Scheduled rule not found")
    changes = payload.model_dump(exclude_unset=True)
    nulled = [f for f in _NON_NULLABLE if f in changes and changes[f] is None]
    if nulled:
        raise HTTPException(
            status_code=422,
            detail=f"field(s) {', '.join(nulled)} cannot be null; omit them instead",
        )
    if "account_id" in changes:
        _owned_account(db, changes["account_id"], user.id)
    if "ledger_id" in changes:
        _owned_ledger(db, changes["ledger_id"], user.id)
    if "category_id" in changes:
        if changes["category_id"] is not None:
            _owned_category(db, changes["category_id"], user.id)
    for field, value in changes.items():
        setattr(rule, field, value)
    if "frequency" in changes or "start_date" in changes:
        # occurrences re-derive from the (new) anchor — never iterate forward
        rule.next_due = _derive_next_due(rule.start_date, rule.frequency)
    db.commit()
    db.refresh(rule)
    logger.info("scheduled_updated", rule_id=rule.id, fields=sorted(changes))
    return _read_dto(rule, db)


@router.delete("/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_scheduled(
    rule_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rule = db.get(ScheduledTxn, rule_id)
    if not rule or rule.user_id != user.id:
        raise HTTPException(status_code=404, detail="Scheduled rule not found")
    db.delete(rule)
    db.commit()
    logger.info("scheduled_deleted", rule_id=rule_id, user_id=user.id)
