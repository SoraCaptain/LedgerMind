from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import List, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import get_current_user
from app.database import get_db
from app.models.account import Account
from app.models.category import Category
from app.models.ledger import Ledger
from app.models.transaction import Transaction, TransactionType
from app.models.txn_attachment import TxnAttachment
from app.models.user import User
from app.services import attachment_storage
from app.schemas.transaction import (
    TransactionCreate,
    TransactionRead,
    TransactionUpdate,
    normalize_txn_date,
)
from app.services.exchange_rate import get_rate
from app.services.proxy import (
    ensure_proxy_income_category,
    proxy_legs,
    resolve_proxy_original,
)
from app.services.refunds import (
    check_refund_cap,
    refund_legs,
    refunded_base_total,
    resolve_refund_original,
)

router = APIRouter(prefix="/transactions", tags=["transactions"])
logger = structlog.get_logger()


def _backdate_on(txn_dt: Optional[datetime]) -> Optional[str]:
    """ISO date for rate lookup when the txn happened in the past — a
    backdated conversion uses the ECB reference of its own day, not today's."""
    if txn_dt is None:
        return None
    return txn_dt.date().isoformat() if txn_dt.date() < datetime.utcnow().date() else None


def _compute_base_amount(
    original_amount: Decimal,
    currency: str,
    manual_rate: Optional[Decimal],
    base_currency: str,
    on_date: Optional[str] = None,
) -> tuple[Optional[Decimal], Decimal]:
    """
    Returns (exchange_rate, base_amount).
    When currency == base_currency: exchange_rate is None (no conversion needed).
    Otherwise: uses manual_rate or fetches — at the ECB reference of on_date
    for a backdated txn, degrading to live on a dated miss; raises 503 when
    neither serves.
    """
    if currency == base_currency:
        return None, original_amount

    if manual_rate is not None:
        return manual_rate, original_amount * manual_rate

    fetched = get_rate(currency, base_currency, on_date)
    if fetched is None and on_date:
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


def _owned_account(db: Session, account_id: int, user_id: int) -> Account:
    """Account lookup scoped to the owner — 404 for missing AND foreign rows
    (a plain 404 avoids leaking other users' entity ids)."""
    acc = db.get(Account, account_id)
    if not acc or acc.user_id != user_id:
        raise HTTPException(status_code=404, detail="Account not found")
    return acc


def _owned_ledger(db: Session, ledger_id: int, user_id: int) -> Ledger:
    led = db.get(Ledger, ledger_id)
    if not led or led.owner_id != user_id:
        raise HTTPException(status_code=404, detail="Ledger not found")
    return led


def _owned_category(db: Session, category_id: int, user_id: int) -> Category:
    cat = db.get(Category, category_id)
    if not cat or cat.user_id != user_id:
        raise HTTPException(status_code=404, detail="Category not found")
    return cat


def _account_currency(account: Account) -> str:
    return (account.default_currency if account.default_currency else settings.BASE_CURRENCY).upper()


@router.post("/", response_model=TransactionRead, status_code=status.HTTP_201_CREATED)
def create_transaction(payload: TransactionCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    user_id = user.id
    # ownership-scoped lookups: ids are client-supplied — a foreign id must
    # 404, never resolve (no cross-user references may be persisted)
    account = _owned_account(db, payload.account_id, user_id)
    to_account = _owned_account(db, payload.to_account_id, user_id) if payload.to_account_id else None
    if payload.category_id is not None:
        _owned_category(db, payload.category_id, user_id)

    # Cross-currency transfer: to_currency is derived from the destination
    # account; the transfer currency is the from-account's own currency.
    if payload.type == TransactionType.transfer:
        from_cur = _account_currency(account)
        if payload.currency.upper() != from_cur:
            raise HTTPException(
                status_code=422,
                detail=f"transfer 必须用转出账户货币 {from_cur}（收到 {payload.currency.upper()}）",
            )
    if payload.to_amount is not None:
        dest_cur = _account_currency(to_account) if to_account else None
        if dest_cur is None:
            raise HTTPException(status_code=422, detail="to_amount requires a to_account_id")
        if dest_cur == payload.currency.upper():
            raise HTTPException(
                status_code=422,
                detail=(
                    f"to_amount is meaningless here: destination account "
                    f"currency ({dest_cur}) equals the transfer currency"
                ),
            )
        to_amount, to_currency = payload.to_amount, dest_cur
    elif payload.type == TransactionType.transfer:
        to_amount = None
        dest_cur = _account_currency(to_account)
        # cross-currency snapshot even without a known amount — the to-side
        # display falls back to it, not the (foreign) txn currency
        to_currency = dest_cur if dest_cur != payload.currency.upper() else None
    else:
        to_amount, to_currency = None, None

    # Base currency = the ledger's currency (same semantics as the agent path;
    # AGENTS.md: exchange_rate is NULL when currency == ledger.currency).
    # Adjustments are the exception: they are account-scoped, denominated in
    # the account's own currency with no conversion, and carry no ledger
    # (ledger_id NULL — enforced by ck_transactions_ledger_scope).
    refund_original = None
    proxy_original = None
    if payload.type == TransactionType.adjustment:
        if payload.currency.upper() != _account_currency(account):
            raise HTTPException(
                status_code=422,
                detail=f"adjustment 必须用账户货币 {_account_currency(account)}（收到 {payload.currency.upper()}）",
            )
        base_currency = payload.currency.upper()
        exchange_rate, base_amount = None, payload.original_amount
    else:
        ledger = _owned_ledger(db, payload.ledger_id, user_id)
        base_currency = ledger.currency or settings.BASE_CURRENCY
        if payload.type == TransactionType.refund:
            refund_original = resolve_refund_original(
                db, user_id, payload.refunded_txn_id, payload.ledger_id
            )
            if payload.currency.upper() == (refund_original.currency or "").upper():
                # same-currency refund inherits the original's booking rate:
                # the booked net equals the fee, immune to rate drift between
                # the two legs — no independent rate decision exists here
                exchange_rate = refund_original.exchange_rate
                base_amount = (
                    payload.original_amount * exchange_rate
                    if exchange_rate is not None
                    else payload.original_amount
                )
            else:
                exchange_rate, base_amount = _compute_base_amount(
                    payload.original_amount, payload.currency, payload.exchange_rate, base_currency,
                    _backdate_on(payload.txn_date),
                )
        elif payload.type == TransactionType.proxy_in:
            # mirror of the refund inheritance: a same-currency repayment
            # inherits the advance's booking rate so the surplus is exactly
            # the original-currency margin, immune to rate drift between the
            # legs (PROXY_DESIGN §5.2)
            proxy_original = resolve_proxy_original(
                db, user_id, payload.proxy_txn_id, payload.ledger_id
            )
            if payload.currency.upper() == (proxy_original.currency or "").upper():
                exchange_rate = proxy_original.exchange_rate
                base_amount = (
                    payload.original_amount * exchange_rate
                    if exchange_rate is not None
                    else payload.original_amount
                )
            else:
                exchange_rate, base_amount = _compute_base_amount(
                    payload.original_amount, payload.currency, payload.exchange_rate, base_currency,
                    _backdate_on(payload.txn_date),
                )
        else:
            exchange_rate, base_amount = _compute_base_amount(
                payload.original_amount, payload.currency, payload.exchange_rate, base_currency,
                _backdate_on(payload.txn_date),
            )

    # Refund: resolve the linked expense (owned / expense / same ledger),
    # cap the cumulative refunds in base currency, and default the display
    # snapshot (category/title/merchant) from the original when omitted
    refunded_txn_id = None
    category_id = payload.category_id
    title = payload.title
    merchant = payload.merchant
    if payload.type == TransactionType.refund:
        # refund_original is always resolved above (refund ≠ adjustment)
        check_refund_cap(
            db, refund_original, payload.original_amount, payload.currency, base_amount
        )
        refunded_txn_id = refund_original.id
        category_id = category_id if category_id is not None else refund_original.category_id
        title = title or refund_original.title
        merchant = merchant or refund_original.merchant

    # Proxy legs: resolve the link (owned / proxy_out / same ledger —
    # proxy_original above), NO cap (over-repayment is the feature) and NO
    # display snapshot (a repayment is independent consideration, not a
    # correction of the advance). First proxy txn of the user lazily creates
    # the fixed surplus category 「代购收入」 (PROXY_DESIGN §4/§5.5).
    proxy_txn_id = None
    if payload.type == TransactionType.proxy_in:
        # proxy_original is always resolved above (proxy_in ≠ adjustment)
        proxy_txn_id = proxy_original.id
    if payload.type in (TransactionType.proxy_out, TransactionType.proxy_in):
        ensure_proxy_income_category(db, user_id)

    # Convert item_lines Pydantic models → list[dict] for JSON column.
    # mode="json" renders Decimal as str — psycopg2 cannot json-encode Decimal.
    item_lines_raw = None
    if payload.item_lines:
        item_lines_raw = [line.model_dump(mode="json", exclude_none=True) for line in payload.item_lines]

    # Cross-currency markers are derived, not trusted from the payload —
    # same invariant as the PUT path and the agent record node: the txn
    # currency when ≠ ledger base, rate = the booked exchange_rate.
    txn_currency = payload.currency.upper()
    foreign_currency = txn_currency if txn_currency != base_currency else None
    foreign_currency_rate = exchange_rate if foreign_currency is not None else None

    tx = Transaction(
        type=payload.type,
        ledger_id=None if payload.type == TransactionType.adjustment else payload.ledger_id,
        user_id=user_id,
        category_id=category_id,
        account_id=payload.account_id,
        to_account_id=payload.to_account_id,
        refunded_txn_id=refunded_txn_id,
        proxy_txn_id=proxy_txn_id,
        proxy_closed=bool(payload.proxy_closed) if payload.type == TransactionType.proxy_out else False,
        to_amount=to_amount,
        to_currency=to_currency,
        original_amount=payload.original_amount,
        currency=payload.currency,
        exchange_rate=exchange_rate,
        base_amount=base_amount,
        base_currency=base_currency,
        title=title,
        description=payload.description,
        merchant=merchant,
        item_lines=item_lines_raw,
        foreign_currency=foreign_currency,
        foreign_currency_rate=foreign_currency_rate,
        notes=payload.notes,
        txn_date=normalize_txn_date(payload.txn_date) or datetime.utcnow(),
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
    ledger_id: Optional[int] = None,
    account_id: Optional[int] = None,
    category_id: Optional[int] = None,
    currency: Optional[str] = None,
    tx_type: Optional[str] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(Transaction).filter(Transaction.user_id == user.id)
    if ledger_id:
        q = q.filter(Transaction.ledger_id == ledger_id)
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
        q = q.filter(Transaction.txn_date >= from_date)
    if to_date:
        # exclusive upper bound = next midnight, so same-day txns are included
        q = q.filter(Transaction.txn_date < to_date + timedelta(days=1))
    # Sort by actual occurrence time; id as tiebreaker so same-day entries
    # (date-only txn_date = midnight) stay in stable, most-recently-recorded-first order.
    return (
        q.order_by(Transaction.txn_date.desc(), Transaction.id.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )


@router.get("/{tx_id}", response_model=TransactionRead)
def get_transaction(tx_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    tx = db.get(Transaction, tx_id)
    if not tx or tx.user_id != user.id:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return tx


@router.put("/{tx_id}", response_model=TransactionRead)
def update_transaction(
    tx_id: int,
    payload: TransactionUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tx = db.get(Transaction, tx_id)
    if not tx or tx.user_id != user.id:
        raise HTTPException(status_code=404, detail="Transaction not found")

    updates = payload.model_dump(exclude_unset=True)

    # ── refund immutability ──
    # the link is part of the refund's identity and its type is load-bearing
    # for stats: re-linking or re-typing happens by delete + recreate
    if "refunded_txn_id" in updates:
        raise HTTPException(status_code=422, detail="refunded_txn_id 不可修改；要换目标请删除后重记")
    if "proxy_txn_id" in updates:
        raise HTTPException(status_code=422, detail="proxy_txn_id 不可修改；要换目标请删除后重记")
    eff_type = updates.get("type") or tx.type
    if (tx.type == TransactionType.refund) != (eff_type == TransactionType.refund):
        raise HTTPException(
            status_code=422, detail="退款交易不能转型（其他交易也不能改成退款）；请删除后重记"
        )
    _proxy_types = (TransactionType.proxy_out, TransactionType.proxy_in)
    if (tx.type in _proxy_types) != (eff_type in _proxy_types) or (
        tx.type in _proxy_types and tx.type != eff_type
    ):
        raise HTTPException(
            status_code=422, detail="代购交易不能转型（其他交易也不能改成代购）；请删除后重记"
        )
    # proxy_closed only bites on a proxy_out advance; surplus/shortfall are
    # stateless derivations, so close/reopen needs no extra re-validation
    if "proxy_closed" in updates and eff_type != TransactionType.proxy_out:
        raise HTTPException(status_code=422, detail="proxy_closed 只能在代购垫付（proxy_out）上设置")

    # category references are client-supplied ids — scope them to the owner
    if "category_id" in updates and updates["category_id"] is not None:
        _owned_category(db, updates["category_id"], user.id)
    # payer account is client-supplied too (PUT can move a txn to any account)
    if "account_id" in updates and updates["account_id"] is not None:
        _owned_account(db, updates["account_id"], user.id)

    # ── transfer destination amount (to_amount / to_currency) ──
    # valid only for its basis (amount / currency / both accounts): a VALUE
    # change there without a new to_amount clears it; so does retyping the txn.
    if "to_account_id" in updates and updates["to_account_id"] is not None:
        _owned_account(db, updates["to_account_id"], user.id)
    effective_type = updates.get("type") or tx.type
    if "to_amount" in updates:
        if updates["to_amount"] is not None:
            if effective_type != TransactionType.transfer:
                raise HTTPException(status_code=422, detail="to_amount is only allowed on transfer transactions")
            if updates["to_amount"] <= 0:
                raise HTTPException(status_code=422, detail="to_amount must be positive")
            dest_id = updates.get("to_account_id", tx.to_account_id)
            if dest_id is None:
                raise HTTPException(status_code=422, detail="to_amount requires a to_account_id")
            dest_cur = _account_currency(_owned_account(db, dest_id, user.id))
            eff_currency = (updates.get("currency", tx.currency) or "").upper()
            if dest_cur == eff_currency:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"to_amount is meaningless here: destination account "
                        f"currency ({dest_cur}) equals the transfer currency"
                    ),
                )
            updates["to_currency"] = dest_cur
        else:
            updates["to_currency"] = None
    elif effective_type != TransactionType.transfer or any(
        f in updates and updates[f] != getattr(tx, f)
        for f in ("original_amount", "currency", "account_id", "to_account_id")
    ):
        updates["to_amount"] = None
        updates["to_currency"] = None

    # Same invariant as create, on the EFFECTIVE post-update state: a legacy
    # violating row must be fixed in the same PUT, not re-saved as-is.
    if effective_type == TransactionType.transfer:
        eff_from_id = updates.get("account_id") or tx.account_id
        eff_from_cur = _account_currency(_owned_account(db, eff_from_id, user.id))
        eff_currency = (updates.get("currency") or tx.currency or "").upper()
        if eff_currency != eff_from_cur:
            raise HTTPException(
                status_code=422,
                detail=f"transfer 必须用转出账户货币 {eff_from_cur}（收到 {eff_currency}）",
            )
        # cross-currency destination snapshot when no amount is known — also
        # backfills legacy rows whose to_currency was left NULL
        if updates.get("to_amount", tx.to_amount) is None:
            dest_id = updates.get("to_account_id") or tx.to_account_id
            eff_dest_cur = _account_currency(_owned_account(db, dest_id, user.id))
            updates["to_currency"] = eff_dest_cur if eff_dest_cur != eff_currency else None

    # Convert item_lines Pydantic models → list[dict] for JSON column
    if "item_lines" in updates and updates["item_lines"] is not None:
        updates["item_lines"] = [
            line.model_dump(exclude_none=True) if hasattr(line, "model_dump") else line
            for line in updates["item_lines"]
        ]

    # Date-only txn_date → fill with the update moment's time-of-day
    if updates.get("txn_date") is not None:
        updates["txn_date"] = normalize_txn_date(updates["txn_date"])

    # Ledger move: validate scope, then re-denominate the base conversion
    # against the NEW ledger's currency (same conventions as create). A
    # same-currency move just relinks; cross-currency moves recompute
    # exchange_rate/base_amount and the foreign-currency markers.
    ledger_changed = "ledger_id" in updates and updates["ledger_id"] != tx.ledger_id
    new_ledger = None
    if ledger_changed:
        if tx.type == TransactionType.adjustment:
            raise HTTPException(
                status_code=422,
                detail="adjustment 交易不属于任何账本，不能修改账本",
            )
        if tx.type == TransactionType.refund:
            raise HTTPException(
                status_code=422,
                detail="退款必须与原支出同账本，不能迁移",
            )
        if tx.type == TransactionType.proxy_in:
            raise HTTPException(
                status_code=422,
                detail="代购回款必须与垫付同账本，不能迁移",
            )
        if tx.type == TransactionType.proxy_out and proxy_legs(db, tx.id):
            raise HTTPException(
                status_code=422,
                detail="该垫付已有回款腿，迁移会拆散配对；先删除回款交易",
            )
        if updates["ledger_id"] is None:
            raise HTTPException(
                status_code=422,
                detail="非 adjustment 交易必须关联一个账本（ledger_id 不能为空）",
            )
        new_ledger = _owned_ledger(db, updates["ledger_id"], user.id)

    base_currency = tx.base_currency
    if ledger_changed:
        base_currency = (new_ledger.currency if new_ledger.currency else settings.BASE_CURRENCY).upper()
        updates["base_currency"] = base_currency

    # Recalculate base_amount if amount/currency changed or the base currency moved
    recalc_fields = {"original_amount", "currency", "exchange_rate"}
    if recalc_fields & updates.keys() or base_currency != tx.base_currency:
        new_amount = updates.get("original_amount", tx.original_amount)
        new_currency = (updates.get("currency", tx.currency) or "").upper()
        new_rate = updates.get("exchange_rate", tx.exchange_rate)
        # rate re-derivation keys on the EFFECTIVE date — a date fix in the
        # same PUT must not re-derive at the stale old date
        effective_dt = updates.get("txn_date", tx.txn_date)
        exchange_rate, base_amount = _compute_base_amount(
            new_amount, new_currency, new_rate, base_currency, _backdate_on(effective_dt)
        )
        updates["exchange_rate"] = exchange_rate
        updates["base_amount"] = base_amount
        # keep cross-currency markers in sync with the (possibly new) base
        updates["foreign_currency"] = new_currency if new_currency != base_currency else None
        updates["foreign_currency_rate"] = exchange_rate if new_currency != base_currency else None

    for field, value in updates.items():
        setattr(tx, field, value)

    # ── refund caps on the post-update state ──
    # a refund edit re-checks its own cap; an expense edit must not shrink
    # below its refunds (would strand over-refunded totals). Dimension rule:
    # same-currency legs compare in the original currency, cross-currency
    # legs in the ledger base (refund_legs)
    if tx.type == TransactionType.refund:
        check_refund_cap(
            db,
            db.get(Transaction, tx.refunded_txn_id),
            tx.original_amount,
            tx.currency,
            tx.base_amount,
            exclude_id=tx.id,
        )
    elif tx.type == TransactionType.expense:
        sum_orig, sum_base, all_same = refund_legs(db, tx)
        refunded, cap_amt, dim = (
            (sum_orig, tx.original_amount, "原币") if all_same else (sum_base, tx.base_amount, "账本币")
        )
        if refunded > cap_amt:
            raise HTTPException(
                status_code=422, detail=f"金额低于已退累计 {refunded}（{dim}），不能改小"
            )

    db.commit()
    db.refresh(tx)
    logger.info("transaction_updated", tx_id=tx_id)
    return tx


@router.delete("/{tx_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_transaction(tx_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    tx = db.get(Transaction, tx_id)
    if not tx or tx.user_id != user.id:
        raise HTTPException(status_code=404, detail="Transaction not found")
    # an expense with refunds cannot vanish while its refunds still net
    # against it — delete the refunds first
    if db.query(Transaction.id).filter(Transaction.refunded_txn_id == tx_id).first() is not None:
        raise HTTPException(
            status_code=409, detail="该支出有退款记录，先删除退款交易"
        )
    # likewise an advance with repayments (the surplus keys on the pairing)
    if db.query(Transaction.id).filter(Transaction.proxy_txn_id == tx_id).first() is not None:
        raise HTTPException(
            status_code=409, detail="该垫付有回款记录，先删除回款交易"
        )
    # attachments: rows go with the txn (plain FK, no DB cascade), files after
    keys = [
        row[0] for row in db.query(TxnAttachment.storage_key)
        .filter(TxnAttachment.txn_id == tx_id).all()
    ]
    db.query(TxnAttachment).filter(TxnAttachment.txn_id == tx_id).delete(synchronize_session=False)
    db.delete(tx)
    db.commit()
    for key in keys:
        attachment_storage.delete_files(key)
    logger.info("transaction_deleted", tx_id=tx_id, attachments_removed=len(keys))
