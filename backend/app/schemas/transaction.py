from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, field_validator, model_validator

from app.models.transaction import TransactionType


def normalize_txn_date(dt: Optional[datetime]) -> Optional[datetime]:
    """Fill date-only txn_date (exactly midnight) with the recording time-of-day.

    A date-only value ("2026-09-24") parses to midnight, meaning the time of
    day is unknown; use the recording moment's clock time (naive UTC, matching
    created_at) so intra-day ordering and display are precise to the second.
    Values that already carry a time component are returned unchanged.
    """
    if dt is None:
        return None
    if (dt.hour, dt.minute, dt.second, dt.microsecond) == (0, 0, 0, 0):
        now = datetime.utcnow().replace(microsecond=0)
        return dt.replace(hour=now.hour, minute=now.minute, second=now.second)
    return dt


def to_storage_utc(dt: Optional[datetime], tz_name: str) -> Optional[datetime]:
    """Re-base a naive wall-clock datetime from tz_name to naive UTC.

    Source bills (CSV/Excel/statement extracts) carry the recording device's
    local time; txn_date is stored naive-UTC (frontend renders with a Z).
    An aware input keeps its own stated offset (converted, not discarded).
    Date-only values (exactly midnight) pass through unchanged — the time
    component is unknown and normalize_txn_date fills it from the recording
    clock instead.
    """
    if dt is None:
        return dt
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    if (dt.hour, dt.minute, dt.second, dt.microsecond) == (0, 0, 0, 0):
        return dt
    offset = dt.replace(tzinfo=ZoneInfo(tz_name)).utcoffset()
    return dt - offset if offset else dt


class ItemLine(BaseModel):
    """A single line item from a receipt / invoice."""
    name: str
    qty: Optional[Decimal] = None
    unit_price: Optional[Decimal] = None
    total: Optional[Decimal] = None
    category: Optional[str] = None  # per-line category override


class TransactionCreate(BaseModel):
    type: TransactionType
    # required for every type except adjustment (account-scoped, no ledger);
    # must be omitted for adjustment — see validate_ledger_scope
    ledger_id: Optional[int] = None
    category_id: Optional[int] = None
    account_id: int
    to_account_id: Optional[int] = None
    # the original expense a refund nets against — required for type=refund,
    # forbidden for every other type
    refunded_txn_id: Optional[int] = None
    # the proxy_out advance a proxy_in repayment settles against — required
    # for type=proxy_in, forbidden for every other type
    proxy_txn_id: Optional[int] = None
    # 坏账实现标记: only meaningful on type=proxy_out (TRUE = 认赔，缺口进垫付月支出)
    proxy_closed: Optional[bool] = None
    # actual amount the destination received, in its own currency — cross-
    # currency transfers only; to_currency is derived server-side, not trusted
    to_amount: Optional[Decimal] = None
    original_amount: Decimal
    currency: str
    exchange_rate: Optional[Decimal] = None  # manual override or auto-fetched
    # ── description (NEW) ──
    title: Optional[str] = None
    description: Optional[str] = None
    merchant: Optional[str] = None
    item_lines: Optional[list[ItemLine]] = None
    # ── cross-currency markers (NEW) ──
    foreign_currency: Optional[str] = None
    foreign_currency_rate: Optional[Decimal] = None
    # ── actual occurrence time; defaults to now when omitted ──
    txn_date: Optional[datetime] = None
    # ── existing ──
    notes: Optional[str] = None

    @field_validator("currency", "foreign_currency")
    @classmethod
    def validate_currency_code(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and len(v) != 3:
            raise ValueError("Currency must be a 3-letter ISO 4217 code")
        return v.upper() if v else v

    @model_validator(mode="after")
    def validate_transfer_fields(self) -> "TransactionCreate":
        if self.type == TransactionType.transfer and self.to_account_id is None:
            raise ValueError("Transfer transactions require a to_account_id")
        if self.to_amount is not None:
            if self.type != TransactionType.transfer:
                raise ValueError("to_amount is only allowed on transfer transactions")
            if self.to_amount <= 0:
                raise ValueError("to_amount must be positive")
        if self.type == TransactionType.refund:
            if self.refunded_txn_id is None:
                raise ValueError("refund transactions require refunded_txn_id (the original expense)")
            if self.to_account_id is not None:
                raise ValueError("refund transactions have no destination account")
        elif self.refunded_txn_id is not None:
            raise ValueError("refunded_txn_id is only allowed on refund transactions")
        if self.type == TransactionType.proxy_in:
            if self.proxy_txn_id is None:
                raise ValueError("proxy_in transactions require proxy_txn_id (the proxy_out advance)")
            if self.to_account_id is not None:
                raise ValueError("proxy_in transactions have no destination account")
        elif self.proxy_txn_id is not None:
            raise ValueError("proxy_txn_id is only allowed on proxy_in transactions")
        if self.proxy_closed is not None and self.type != TransactionType.proxy_out:
            raise ValueError("proxy_closed is only allowed on proxy_out transactions")
        # adjustment txns carry a SIGNED amount (positive=increase,
        # negative=decrease); all other types must stay positive
        if self.type == TransactionType.adjustment:
            if self.original_amount == 0:
                raise ValueError("Adjustment amount must be non-zero")
            if self.ledger_id is not None:
                raise ValueError("Adjustment transactions belong to no ledger; omit ledger_id")
        elif self.original_amount <= 0:
            raise ValueError("Amount must be positive")
        elif self.ledger_id is None:
            raise ValueError("ledger_id is required for non-adjustment transactions")
        return self


class TransactionUpdate(BaseModel):
    type: Optional[TransactionType] = None
    # moving to another ledger re-denominates the base conversion against
    # the new ledger's currency (see update_transaction); adjustments carry
    # no ledger and reject this field
    ledger_id: Optional[int] = None
    category_id: Optional[int] = None
    account_id: Optional[int] = None
    to_account_id: Optional[int] = None
    # immutable link: present in any form → 422 (refunds are created/deleted,
    # never re-linked or re-typed — see update_transaction)
    refunded_txn_id: Optional[int] = None
    # immutable link likewise: a proxy_in and its link are created together
    # or not at all (surplus math keys on the pairing)
    proxy_txn_id: Optional[int] = None
    # TRUE = 认赔关闭 (shortfall restates into expense); FALSE = reopen.
    # Only settable on proxy_out — enforced against the effective type in
    # update_transaction
    proxy_closed: Optional[bool] = None
    to_amount: Optional[Decimal] = None  # None clears it (falls back to conversion)
    original_amount: Optional[Decimal] = None
    currency: Optional[str] = None
    exchange_rate: Optional[Decimal] = None
    # ── description ──
    title: Optional[str] = None
    description: Optional[str] = None
    merchant: Optional[str] = None
    item_lines: Optional[list[ItemLine]] = None
    # ── cross-currency ──
    foreign_currency: Optional[str] = None
    foreign_currency_rate: Optional[Decimal] = None
    # ── actual occurrence time ──
    txn_date: Optional[datetime] = None
    # ── existing ──
    notes: Optional[str] = None

    @field_validator("currency", "foreign_currency")
    @classmethod
    def validate_currency_code(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and len(v) != 3:
            raise ValueError("Currency must be a 3-letter ISO 4217 code")
        return v.upper() if v else v


class TransactionRead(BaseModel):
    id: int
    type: TransactionType
    ledger_id: Optional[int] = None  # NULL for adjustments (account-scoped)
    user_id: Optional[int] = None
    category_id: Optional[int]
    account_id: int
    to_account_id: Optional[int]
    to_amount: Optional[Decimal] = None
    to_currency: Optional[str] = None
    # NULL except on refunds: the original expense this row nets against
    refunded_txn_id: Optional[int] = None
    # NULL except on proxy_in: the proxy_out advance this row settles against
    proxy_txn_id: Optional[int] = None
    # FALSE except on a closed (认赔) proxy_out advance
    proxy_closed: bool = False
    original_amount: Decimal
    currency: str
    exchange_rate: Optional[Decimal]
    base_amount: Decimal
    base_currency: str
    # ── description ──
    title: Optional[str] = None
    description: Optional[str] = None
    merchant: Optional[str] = None
    item_lines: Optional[list[Any]] = None
    # ── cross-currency ──
    foreign_currency: Optional[str] = None
    foreign_currency_rate: Optional[Decimal] = None
    # ── actual occurrence time of the transaction ──
    txn_date: Optional[datetime] = None
    # ── existing ──
    notes: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class TransactionSummary(BaseModel):
    """Totals for ONE currency (= the ledger currency the txns were booked in)."""

    base_currency: str
    total_income: Decimal
    total_expense: Decimal
    net: Decimal
    transaction_count: int


class TransactionSummaryByCurrency(BaseModel):
    """Summary grouped by transactions.base_currency. base_amount is denominated
    in its ledger's currency, so cross-currency aggregation is not offered —
    callers render each group separately."""

    groups: list[TransactionSummary]
