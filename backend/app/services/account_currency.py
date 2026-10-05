"""Cascade an account's currency change onto its transactions.

Changing ``accounts.default_currency`` re-denominates the account: the opening
balance keeps its numeral but is now meant in the new currency, so every
transaction that was recorded in the OLD account currency must follow, else
``transaction_flows`` would mix currencies (a CNY numeral subtracted from a
USD balance). :func:`cascade_account_currency` performs that re-labeling in
place — amounts keep their numerals (this is a re-denomination, not a value
conversion) — and recomputes each affected txn's ledger-base conversion
(``exchange_rate`` / ``base_amount`` / ``foreign_currency`` markers) with the
same conventions the create paths use.

Scope rules:
- Only txns whose payer is this account (``account_id``) and whose
  ``currency`` equals the old account currency are re-labeled. A txn recorded
  in a genuinely foreign currency on the account (a JPY expense on a CNY
  card) keeps its currency — it was real JPY.
- Transfers INTO the account (``to_account_id``) keep the payer's currency:
  the money left the source account in that currency. Their recorded
  destination amount (``to_amount``/``to_currency``) IS re-labeled when the
  snapshot currency matches the old account currency — same
  re-denomination philosophy as the payer side (numeral kept).
- ``balance_adjustments`` audit rows are historical snapshots and are never
  rewritten.
"""

from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.account import Account
from app.models.transaction import Transaction, TransactionType
from app.services.exchange_rate import get_rate


def cascade_account_currency(
    db: Session, *, account: Account, new_currency: str
) -> dict:
    """Re-denominate ``account`` (and its old-currency txns) into ``new_currency``.

    Adds and flushes, never commits — the caller owns the transaction. Rates
    needed for the new ``base_amount`` values are fetched (and validated)
    BEFORE anything is mutated, so a ``ValueError`` (rate unavailable) leaves
    the account and its txns untouched and callers don't need to roll back.
    Returns a summary dict: ``changed`` / ``old_currency`` / ``new_currency``
    / ``updated`` (number of txns re-labeled).
    """
    new_cur = (new_currency or "").strip().upper()
    old_cur = (account.default_currency or settings.BASE_CURRENCY).upper()
    if not new_cur:
        raise ValueError("new_currency is required (3-letter ISO 4217 code)")
    if new_cur == old_cur:
        return {"changed": False, "old_currency": old_cur, "new_currency": new_cur, "updated": 0, "updated_transfers_in": 0}

    txns = (
        db.query(Transaction)
        .filter(
            Transaction.account_id == account.id,
            func.upper(Transaction.currency) == old_cur,
        )
        .all()
    )

    # Ledger (base) currencies whose txns need a NEW→base rate. Adjustments
    # are account-scoped (base follows the account, no rate involved).
    base_currencies = {
        t.base_currency.upper()
        for t in txns
        if t.type != TransactionType.adjustment and t.base_currency
    }
    rates: dict[str, Decimal | None] = {}
    for base in base_currencies:
        if base == new_cur:
            rates[base] = None  # no conversion needed
            continue
        fetched = get_rate(new_cur, base)
        if fetched is None:
            raise ValueError(
                f"Cannot fetch exchange rate {new_cur}→{base} needed to "
                f"re-denominate account '{account.name}' into {new_cur}; "
                "currency left unchanged. Retry later."
            )
        rates[base] = Decimal(str(fetched))

    for txn in txns:
        txn.currency = new_cur
        if txn.type == TransactionType.adjustment or not txn.base_currency:
            # Account-scoped, no ledger, no conversion — see
            # record_balance_adjustment for the create-side convention.
            txn.base_currency = new_cur
            txn.exchange_rate = None
            txn.base_amount = txn.original_amount
            txn.foreign_currency = None
            txn.foreign_currency_rate = None
            continue
        base = txn.base_currency.upper()
        if base == new_cur:  # new currency == ledger currency: no conversion
            txn.exchange_rate = None
            txn.base_amount = txn.original_amount
            txn.foreign_currency = None
            txn.foreign_currency_rate = None
        else:
            rate = rates[base]
            txn.exchange_rate = rate
            txn.base_amount = txn.original_amount * rate
            txn.foreign_currency = new_cur
            txn.foreign_currency_rate = rate

    dest_txns = (
        db.query(Transaction)
        .filter(
            Transaction.to_account_id == account.id,
            func.upper(Transaction.to_currency) == old_cur,
        )
        .all()
    )
    for txn in dest_txns:
        txn.to_currency = new_cur

    account.default_currency = new_cur
    db.flush()

    return {
        "changed": True,
        "old_currency": old_cur,
        "new_currency": new_cur,
        "updated": len(txns),
        "updated_transfers_in": len(dest_txns),
    }
