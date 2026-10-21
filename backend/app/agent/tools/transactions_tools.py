"""Transaction tools — record, query, update, delete with DB session."""

import json
from datetime import datetime
from decimal import Decimal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database import SessionLocal
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.category import Category
from app.models.transaction import Transaction, TransactionType
from app.schemas.transaction import normalize_txn_date
from app.services.exchange_rate import get_rate


def _get_session() -> Session:
    """Get a short-lived DB session for tool execution."""
    return SessionLocal()


class RateFetchError(Exception):
    """Cross-currency conversion with no usable rate (manual, historical,
    live all missing) — refuse the write instead of converting at 1.0."""

    def __init__(self, currency: str, ledger_currency: str):
        super().__init__(
            f"无法获取 {currency}→{ledger_currency} 汇率（服务暂不可用或无该币对）。"
            "请提供汇率后重发，或稍后再试。")
        self.currency = currency
        self.ledger_currency = ledger_currency


def _compute_base(original_amount: Decimal, currency: str, ledger_currency: str, manual_rate: Decimal | None = None, on_date: str | None = None):
    """Quick base-amount computation helper."""
    if currency == ledger_currency:
        return None, original_amount
    if manual_rate is not None:
        return manual_rate, original_amount * manual_rate
    fetched = get_rate(currency, ledger_currency, on_date)
    if fetched is None and on_date is not None:
        # historical miss degrades to the live rate: 1.0 would be wrong by
        # construction, and refusing the record over a fetch gap is worse
        fetched = get_rate(currency, ledger_currency)
    if fetched is None:
        raise RateFetchError(currency, ledger_currency)
    rate = Decimal(str(fetched))
    return rate, original_amount * rate


def _transfer_currency_error(cur: str, account: Account | None) -> str | None:
    """A transfer leaves the from-account in its own currency — any other
    corrupts the from-side balance. Returns the JSON error payload on
    mismatch; None when valid, or when the account row is gone (a legacy
    transfer must stay correctable)."""
    if account is None:
        return None
    from_cur = (account.default_currency or settings.BASE_CURRENCY).upper()
    if cur == from_cur:
        return None
    return json.dumps({
        "error": f"transfer currency must equal the from-account's currency {from_cur} (got {cur})"
    })


def _parse_to_amount(raw) -> Decimal | None:
    """The received amount of a cross-currency transfer: finite and strictly
    positive, else None — a garbage value records no amount rather than a
    wrong one."""
    try:
        val = Decimal(str(raw))
    except Exception:
        return None
    return val if val.is_finite() and val > 0 else None


@tool
def record_transaction(
    tx_type: str,
    ledger_id: int,
    account_id: int,
    original_amount: float,
    currency: str,
    user_id: int | None = None,
    category_id: int | None = None,
    to_account_id: int | None = None,
    to_amount: float | None = None,
    exchange_rate: float | None = None,
    title: str | None = None,
    description: str | None = None,
    merchant: str | None = None,
    notes: str | None = None,
    foreign_currency: str | None = None,
    foreign_currency_rate: float | None = None,
    txn_date: str | None = None,
    config: RunnableConfig | None = None,
) -> str:
    """
    Record a new transaction in the specified ledger.

    Use this tool when the user wants to record a transaction.
    tx_type must be one of: expense, income, transfer.
    When currency differs from the ledger currency, set foreign_currency and foreign_currency_rate.
    For transfers, a to_account_id is required; currency must equal the from-account's
    own currency. For cross-currency transfers, to_amount is the actual amount the
    destination received (to_currency is derived from the to-account server-side).
    txn_date is the ACTUAL occurrence time (ISO string "YYYY-MM-DD" or full datetime).
    Set it when the user mentions when it happened (e.g. "昨天", "上周二", "8月3号");
    omit it (None) when recording something that just happened.

    Production note: the agent records via record_transaction_node; this tool
    has no production caller — it is the REST-semantics twin and the test
    harness for the record path's invariants.
    """
    db = _get_session()
    try:
        ledger = db.get(Ledger, ledger_id)
        # user_id is the server-side identity from graph state — never trust
        # it from user text; without a match everything below must fail closed
        if not ledger or ledger.owner_id != user_id:
            return json.dumps({"error": f"Ledger {ledger_id} not found"})

        # Accounts must belong to the ledger's owner (user-scoped)
        owner_id = ledger.owner_id
        account = (
            db.query(Account)
            .filter(Account.id == account_id, Account.user_id == owner_id)
            .first()
        )
        if not account:
            return json.dumps({"error": f"Account {account_id} not found"})

        cur = currency.upper()
        to_account = None
        tx_to_amount = None
        tx_to_currency = None
        if tx_type == "transfer":
            if not to_account_id:
                return json.dumps({"error": "transfer requires a to_account_id"})
            to_account = db.query(Account).filter(
                Account.id == to_account_id, Account.user_id == owner_id
            ).first()
            if not to_account:
                return json.dumps({"error": f"To-account {to_account_id} not found"})
            err = _transfer_currency_error(cur, account)
            if err:
                return err
            dest_cur = (to_account.default_currency or settings.BASE_CURRENCY).upper()
            if to_amount is not None and dest_cur != cur:
                tx_to_amount = _parse_to_amount(to_amount)
                if tx_to_amount is not None:
                    tx_to_currency = dest_cur
            if tx_to_amount is None and dest_cur != cur:
                # cross-currency snapshot even without a known amount
                tx_to_currency = dest_cur

        if category_id is not None and not db.query(Category).filter(Category.id == category_id, Category.user_id == owner_id).first():
            return json.dumps({"error": f"Category {category_id} not found"})

        amount = Decimal(str(original_amount))
        er = Decimal(str(exchange_rate)) if exchange_rate else None
        fxr = Decimal(str(foreign_currency_rate)) if foreign_currency_rate else None
        parsed_txn_date = None
        if txn_date:
            try:
                parsed_txn_date = datetime.fromisoformat(txn_date)
            except ValueError:
                return json.dumps({"error": f"Invalid txn_date format: {txn_date!r} (expect ISO YYYY-MM-DD or datetime)"})
        # a backdated multi-currency record converts at the rate of the day
        # it happened, not today's
        on_date = (
            parsed_txn_date.date().isoformat()
            if parsed_txn_date is not None and parsed_txn_date.date() < datetime.utcnow().date()
            else None
        )

        computed_rate, base_amount = _compute_base(amount, cur, ledger.currency, er, on_date)

        tx = Transaction(
            type=tx_type,
            ledger_id=ledger_id,
            user_id=ledger.owner_id,
            category_id=category_id,
            account_id=account_id,
            to_account_id=to_account_id,
            to_amount=tx_to_amount,
            to_currency=tx_to_currency,
            original_amount=amount,
            currency=cur,
            exchange_rate=computed_rate,
            base_amount=base_amount,
            base_currency=ledger.currency,
            title=title,
            description=description,
            merchant=merchant,
            notes=notes,
            foreign_currency=foreign_currency.upper() if foreign_currency else None,
            foreign_currency_rate=fxr,
            txn_date=normalize_txn_date(parsed_txn_date),
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)
        return json.dumps({"ok": True, "tx_id": tx.id, "base_amount": str(tx.base_amount), "base_currency": tx.base_currency})
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def query_transactions(
    ledger_id: int | None = None,
    account_id: int | None = None,
    category_id: int | None = None,
    uncategorized: bool = False,
    currency: str | None = None,
    tx_type: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    limit: int = 20,
    order_by: str | None = None,
    config: RunnableConfig | None = None,
) -> str:
    """
    Query transactions with optional filters. Returns recent transactions sorted by date desc.
    order_by="amount_desc"/"amount_asc" ranks by base_amount (ledger-currency value —
    the only cross-currency comparable amount) instead of date: use it for
    金额最高/最低 style questions about original amounts in mixed currencies.

    Use this tool when the user wants to see their transaction history, search for specific transactions,
    or filter by date range, account, category, or type. Date filters match the actual
    transaction occurrence time (txn_date), not the time it was recorded.
    uncategorized=True filters category_id IS NULL (报告里的「未分类」行).
    """
    db = _get_session()
    try:
        q = db.query(Transaction)
        if ledger_id:
            q = q.filter(Transaction.ledger_id == ledger_id)
        if account_id:
            q = q.filter((Transaction.account_id == account_id) | (Transaction.to_account_id == account_id))
        if uncategorized:
            q = q.filter(Transaction.category_id.is_(None))
        elif category_id:
            q = q.filter(Transaction.category_id == category_id)
        if currency:
            q = q.filter(Transaction.currency == currency.upper())
        if tx_type:
            q = q.filter(Transaction.type == tx_type)
        if from_date:
            q = q.filter(Transaction.txn_date >= datetime.fromisoformat(from_date))
        if to_date:
            q = q.filter(Transaction.txn_date <= datetime.fromisoformat(to_date))

        if order_by in ("amount_desc", "amount_asc"):
            amount_col = (Transaction.base_amount.desc() if order_by == "amount_desc"
                          else Transaction.base_amount.asc())
            q = q.order_by(amount_col, Transaction.txn_date.desc(), Transaction.id.desc())
        elif order_by is not None:
            return json.dumps({"error": f"order_by must be amount_desc/amount_asc, got {order_by!r}"})
        else:
            q = q.order_by(Transaction.txn_date.desc(), Transaction.id.desc())
        txs = q.limit(min(limit, 50)).all()
        result = [
            {
                "id": t.id,
                "type": t.type,
                "amount": str(t.original_amount),
                "currency": t.currency,
                "base_amount": str(t.base_amount),
                "base_currency": t.base_currency,
                "title": t.title,
                "merchant": t.merchant,
                "txn_date": t.txn_date.isoformat() if t.txn_date else None,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t in txs
        ]
        return json.dumps(result, ensure_ascii=False, default=str)
    finally:
        db.close()


@tool
def update_transaction(
    tx_id: int,
    user_id: int | None = None,
    tx_type: str | None = None,
    category_id: int | None = None,
    original_amount: float | None = None,
    currency: str | None = None,
    title: str | None = None,
    description: str | None = None,
    merchant: str | None = None,
    notes: str | None = None,
    txn_date: str | None = None,
    proxy_closed: bool | None = None,
    config: RunnableConfig | None = None,
) -> str:
    """Update fields on an existing transaction. Pass only the fields you want to change.
    txn_date is the actual occurrence time (ISO "YYYY-MM-DD" or full datetime), e.g. to fix
    a transaction recorded with the wrong date. proxy_closed (代购垫付认赔) is only
    accepted on a proxy_out advance: true = close (shortfall restates into the advance
    month's expense), false = reopen. user_id is the server-side caller identity
    (graph state) — a txn of another user is indistinguishable from a missing one."""
    db = _get_session()
    try:
        tx = db.get(Transaction, tx_id)
        if not tx or tx.user_id != user_id:
            return json.dumps({"error": f"Transaction {tx_id} not found"})

        if proxy_closed is not None:
            if (tx_type or tx.type) != "proxy_out":
                return json.dumps({"error": "认赔（proxy_closed）只能在代购垫付上设置"})
            tx.proxy_closed = bool(proxy_closed)

        if tx_type:
            tx.type = tx_type
        if category_id is not None:
            if not db.query(Category).filter(Category.id == category_id, Category.user_id == user_id).first():
                return json.dumps({"error": f"Category {category_id} not found"})
            tx.category_id = category_id
        if original_amount is not None:
            tx.original_amount = Decimal(str(original_amount))
        if currency:
            # same invariant as record — validate BEFORE mutating
            if (tx_type or tx.type) == "transfer":
                err = _transfer_currency_error(currency.upper(), db.get(Account, tx.account_id))
                if err:
                    return err
            tx.currency = currency.upper()

        if original_amount is not None or currency:
            # Reuse the existing rate only when the currency itself didn't change
            manual_rate = None if currency else tx.exchange_rate
            # rate re-derivation keys on the EFFECTIVE date — a same-call date
            # fix must not re-derive at the stale old date
            effective_dt = None
            if txn_date is not None:
                try:
                    effective_dt = datetime.fromisoformat(txn_date)
                except ValueError:
                    return json.dumps({"error": f"Invalid txn_date format: {txn_date!r} (expect ISO YYYY-MM-DD or datetime)"})
            elif tx.txn_date is not None:
                effective_dt = tx.txn_date
            on_date = (
                effective_dt.date().isoformat()
                if effective_dt is not None and effective_dt.date() < datetime.utcnow().date()
                else None
            )
            rate, base = _compute_base(tx.original_amount, tx.currency, tx.base_currency, manual_rate, on_date)
            tx.exchange_rate = rate
            tx.base_amount = base
        if title is not None:
            tx.title = title
        if description is not None:
            tx.description = description
        if merchant is not None:
            tx.merchant = merchant
        if notes is not None:
            tx.notes = notes
        if txn_date is not None:
            try:
                tx.txn_date = normalize_txn_date(datetime.fromisoformat(txn_date))
            except ValueError:
                return json.dumps({"error": f"Invalid txn_date format: {txn_date!r} (expect ISO YYYY-MM-DD or datetime)"})

        db.commit()
        db.refresh(tx)
        return json.dumps({"ok": True, "tx_id": tx.id})
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def delete_transaction(tx_id: int, user_id: int | None = None, config: RunnableConfig | None = None) -> str:
    """Delete a transaction by its ID. Use with caution. user_id is the server-side
    caller identity (graph state) — a txn of another user is indistinguishable
    from a missing one."""
    db = _get_session()
    try:
        tx = db.get(Transaction, tx_id)
        if not tx or tx.user_id != user_id:
            return json.dumps({"error": f"Transaction {tx_id} not found"})
        db.delete(tx)
        db.commit()
        return json.dumps({"ok": True})
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()
