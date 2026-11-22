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


def _acc_currency(account: Account) -> str:
    return (account.default_currency or "").upper()


def _validate_transfer_effective(
    db: Session, user_id: int, *, tx_type: str, currency: str,
    account_id: int, to_account_id: int | None, to_amount: float | None,
) -> str | None:
    """Validate the transfer shape on the EFFECTIVE field state; returns the
    to_currency snapshot (None when not a cross-currency fixed transfer).
    Mirrors the manual-transfer REST rules, tightened for recurrence:
    cross-currency requires the fixed to_amount (a recurring transfer is a
    fixed-amount stream, never auto-converted), same-currency rejects it."""
    if tx_type != "transfer":
        if to_account_id is not None or to_amount is not None:
            raise HTTPException(
                status_code=422,
                detail="to_account_id/to_amount only apply to transfer rules",
            )
        return None
    if not to_account_id:
        raise HTTPException(status_code=422, detail="transfer requires to_account_id")
    to_acc = _owned_account(db, to_account_id, user_id)
    acc = _owned_account(db, account_id, user_id)
    if to_account_id == account_id:
        raise HTTPException(status_code=422, detail="to_account_id must differ from account_id")
    if _acc_currency(acc) != currency.upper():
        raise HTTPException(
            status_code=422,
            detail=f"transfer 必须用转出账户货币 {_acc_currency(acc)}（收到 {currency.upper()}）",
        )
    dest_cur = _acc_currency(to_acc)
    if dest_cur == currency.upper():
        if to_amount is not None:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"to_amount is meaningless here: destination account "
                    f"currency ({dest_cur}) equals the transfer currency"
                ),
            )
        return None
    if to_amount is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"cross-currency transfer ({currency.upper()}→{dest_cur}) "
                "requires to_amount — a recurring transfer never auto-converts"
            ),
        )
    return dest_cur


def _read_dto(rule: ScheduledTxn, db: Session) -> ScheduledRead:
    dto = ScheduledRead.model_validate(rule)
    dto.account_name = db.get(Account, rule.account_id).name if rule.account_id else None
    if rule.ledger_id:
        led = db.get(Ledger, rule.ledger_id)
        dto.ledger_name = led.name if led else None
    if rule.category_id:
        cat = db.get(Category, rule.category_id)
        dto.category_name = cat.name if cat else None
    if rule.to_account_id:
        to_acc = db.get(Account, rule.to_account_id)
        dto.to_account_name = to_acc.name if to_acc else None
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
    to_currency = _validate_transfer_effective(
        db, user.id, tx_type=payload.type, currency=payload.currency,
        account_id=payload.account_id, to_account_id=payload.to_account_id,
        to_amount=payload.to_amount,
    )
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
        to_account_id=payload.to_account_id,
        to_amount=payload.to_amount,
        to_currency=to_currency,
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
    if rule.type == "transfer" and "currency" in changes:
        raise HTTPException(
            status_code=422,
            detail="a transfer rule's currency follows its from-account; change account_id instead",
        )
    # flip semantics: turning a transfer back into expense/income drops the
    # transfer fields; the reverse requires to_account_id in the same payload
    if rule.type != "transfer" and changes.get("type") == "transfer":
        if not changes.get("to_account_id"):
            raise HTTPException(
                status_code=422,
                detail="switching to transfer requires to_account_id in the same request",
            )
    if rule.type == "transfer" and changes.get("type") in ("expense", "income"):
        changes = {**changes, "to_account_id": None, "to_amount": None}
    for field, value in changes.items():
        setattr(rule, field, value)
    if rule.to_amount is None:
        rule.to_currency = None  # the pair is set and cleared together
    if rule.type == "transfer" and "to_account_id" in changes and rule.to_account_id:
        # re-snapshot from the new destination's CURRENT currency (an
        # explicit null falls through to the effective validation's 422)
        rule.to_currency = _acc_currency(_owned_account(db, rule.to_account_id, user.id)) \
            if rule.to_amount is not None else None
    _validate_transfer_effective(
        db, user.id, tx_type=rule.type, currency=rule.currency,
        account_id=rule.account_id, to_account_id=rule.to_account_id,
        to_amount=rule.to_amount,
    )
    if "frequency" in changes or "start_date" in changes:
        # occurrences re-derive from the (new) anchor — never iterate forward
        rule.next_due = _derive_next_due(rule.start_date, rule.frequency)
    rule.last_error = None  # any edit clears the skip notice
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
