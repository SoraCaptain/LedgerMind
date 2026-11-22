from typing import List

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.database import get_db
from app.models.account import Account
from app.models.balance_adjustment import BalanceAdjustment
from app.models.scheduled_txn import ScheduledTxn
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.account import (
    AccountCreate, AccountMergeRequest, AccountRead, AccountReorder, AccountSummary,
    AccountUpdate,
)
from app.schemas.balance_adjustment import BalanceAdjustmentCreate, BalanceAdjustmentRead
from app.services.account_balance import account_flow_summary, record_balance_adjustment
from app.services.account_currency import cascade_account_currency

router = APIRouter(prefix="/accounts", tags=["accounts"])
logger = structlog.get_logger()


@router.get("/", response_model=List[AccountRead])
def list_accounts(user: User = Depends(get_current_user), skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    user_id = user.id
    # sort_order first (manual order), NULLs last — the NULL tail keeps its
    # DB order; the frontend applies the pinyin name sort on top (PG's default
    # collation can't do pinyin).
    return (
        db.query(Account)
        .filter(Account.user_id == user_id)
        .order_by(Account.sort_order.is_(None), Account.sort_order, Account.id)
        .offset(skip)
        .limit(limit)
        .all()
    )


@router.post("/", response_model=AccountRead, status_code=status.HTTP_201_CREATED)
def create_account(payload: AccountCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    user_id = user.id
    existing = db.query(Account).filter(
        Account.user_id == user_id, func.lower(Account.name) == payload.name.lower()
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


@router.post("/reorder", response_model=List[AccountRead])
def reorder_accounts(
    payload: AccountReorder, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Persist a manual display order for the user's accounts.

    Full-list semantics: listed ids become sort_order 1..N; the user's
    accounts missing from the list are reset to NULL (alphabetical tail).
    An empty list resets everything to the alphabetical default.
    """
    user_id = user.id
    account_ids = payload.account_ids
    if len(set(account_ids)) != len(account_ids):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="account_ids contains duplicates",
        )
    accounts = db.query(Account).filter(Account.user_id == user_id).all()
    by_id = {a.id: a for a in accounts}
    for acc_id in account_ids:
        if acc_id not in by_id:
            raise HTTPException(
                status_code=404,
                detail=f"Account {acc_id} not found for user {user_id}",
            )
    for idx, acc_id in enumerate(account_ids, start=1):
        by_id[acc_id].sort_order = idx
    listed = set(account_ids)
    for account in accounts:
        if account.id not in listed:
            account.sort_order = None
    db.commit()
    logger.info("accounts_reordered", user_id=user_id, count=len(account_ids))
    return sorted(
        accounts,
        key=lambda a: (a.sort_order is None, a.sort_order or 0, a.id),
    )


@router.get("/{account_id}", response_model=AccountRead)
def get_account(account_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    account = db.query(Account).filter(Account.id == account_id, Account.user_id == user.id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    return account


@router.get("/{account_id}/summary", response_model=AccountSummary)
def get_account_summary(
    account_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Total income / total expense of an account in its own currency.

    A needed exchange rate that cannot be fetched → 503."""
    account = db.query(Account).filter(Account.id == account_id, Account.user_id == user.id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    try:
        return account_flow_summary(db, account)
    except ValueError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@router.put("/{account_id}", response_model=AccountRead)
def update_account(
    account_id: int, payload: AccountUpdate, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Update an account. Changing ``default_currency`` re-denominates it:
    every transaction recorded in the old account currency is cascaded to the
    new one (same numerals, recomputed ledger-base conversion) — see
    ``cascade_account_currency``. A needed exchange rate that cannot be
    fetched aborts the whole update (503) with nothing written."""
    account = db.query(Account).filter(Account.id == account_id, Account.user_id == user.id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    updates = payload.model_dump(exclude_unset=True)
    if "default_currency" in updates:
        new_cur = (updates["default_currency"] or "").upper()
        if new_cur and new_cur != (account.default_currency or "").upper():
            try:
                cascade = cascade_account_currency(db, account=account, new_currency=new_cur)
            except ValueError as e:
                # cascade validated rates before mutating anything
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e)
                )
            if cascade["updated"]:
                logger.info(
                    "account_currency_cascaded",
                    account_id=account_id,
                    old_currency=cascade["old_currency"],
                    new_currency=cascade["new_currency"],
                    txns_updated=cascade["updated"],
                )
        # cascade already set default_currency (or it was a no-op change)
        updates.pop("default_currency")
    for field, value in updates.items():
        setattr(account, field, value)
    db.commit()
    db.refresh(account)
    logger.info("account_updated", account_id=account_id)
    return account


@router.delete("/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_account(account_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Delete an account. Transactions referencing it (payer or transfer
    destination) block deletion with 409; balance adjustments go with it."""
    account = db.query(Account).filter(Account.id == account_id, Account.user_id == user.id).first()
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
    sched_count = db.query(ScheduledTxn).filter(
        (ScheduledTxn.account_id == account_id) | (ScheduledTxn.to_account_id == account_id)
    ).count()
    if sched_count > 0:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Account is referenced by {sched_count} scheduled-recording "
                "rule(s); delete or re-target those first."
            ),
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
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Adjust an account's balance: records an `adjustment` transaction
    (category 「调整」, signed delta, currency = the account's default_currency,
    no conversion, ledger_id = NULL) plus an audit row. The visible balance
    changes through transaction flows; ``accounts.balance`` is not modified."""
    account = db.query(Account).filter(Account.id == account_id, Account.user_id == user.id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    try:
        result = record_balance_adjustment(
            db,
            account=account,
            delta=payload.amount,
            reason=payload.reason,
            adjusted_by=adjusted_by,
        )
    except ValueError as e:
        # helper guarantees no rows were written before raising
        raise HTTPException(status_code=422, detail=str(e))
    db.commit()
    db.refresh(account)

    logger.info(
        "balance_adjusted",
        account_id=account_id,
        amount=str(payload.amount),
        previous=str(result["previous_balance"]),
        new=str(result["new_balance"]),
        transaction_id=result["transaction"].id,
        adjusted_by=adjusted_by,
    )
    return account


@router.get("/{account_id}/adjustments", response_model=List[BalanceAdjustmentRead])
def list_adjustments(
    account_id: int,
    user: User = Depends(get_current_user),
    skip: int = 0,
    limit: int = 50,
    db: Session = Depends(get_db),
):
    """List balance adjustments for an account (scoped to the owner)."""
    account = db.query(Account).filter(Account.id == account_id, Account.user_id == user.id).first()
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


# ── Merge (bulk migrate + delete) ─────────────────────────────────────────────

@router.post("/{account_id}/merge")
def merge_account(
    account_id: int,
    payload: AccountMergeRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Merge this account into target_account_id: transactions (payer and
    transfer destination), balance-adjustment audit rows, aliases and the
    card number move over; the source's name becomes a target alias; the
    source account is deleted. execute=false returns the dry-run summary."""
    from app.services.account_merge import merge_accounts

    try:
        result = merge_accounts(
            db, user_id=user.id, source_id=account_id,
            target_id=payload.target_account_id, execute=payload.execute,
            keep_source=payload.keep_source)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if payload.execute:
        db.commit()
        logger.info("accounts_merged", source_id=account_id,
                    target_id=payload.target_account_id, user_id=user.id)
    return result
