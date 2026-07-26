from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from pydantic import BaseModel, field_validator, model_validator

from app.models.transaction import TransactionType


class ItemLine(BaseModel):
    """A single line item from a receipt / invoice."""
    name: str
    qty: Optional[Decimal] = None
    unit_price: Optional[Decimal] = None
    total: Optional[Decimal] = None
    category: Optional[str] = None  # per-line category override


class TransactionCreate(BaseModel):
    type: TransactionType
    ledger_id: int
    category_id: Optional[int] = None
    account_id: int
    to_account_id: Optional[int] = None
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
    # ── existing ──
    notes: Optional[str] = None

    @field_validator("currency", "foreign_currency")
    @classmethod
    def validate_currency_code(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and len(v) != 3:
            raise ValueError("Currency must be a 3-letter ISO 4217 code")
        return v.upper() if v else v

    @field_validator("original_amount")
    @classmethod
    def validate_amount(cls, v: Decimal) -> Decimal:
        if v <= 0:
            raise ValueError("Amount must be positive")
        return v

    @model_validator(mode="after")
    def validate_transfer_fields(self) -> "TransactionCreate":
        if self.type == TransactionType.transfer and self.to_account_id is None:
            raise ValueError("Transfer transactions require a to_account_id")
        return self


class TransactionUpdate(BaseModel):
    type: Optional[TransactionType] = None
    category_id: Optional[int] = None
    account_id: Optional[int] = None
    to_account_id: Optional[int] = None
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
    ledger_id: int
    user_id: Optional[int] = None
    category_id: Optional[int]
    account_id: int
    to_account_id: Optional[int]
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
    # ── existing ──
    notes: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class TransactionSummary(BaseModel):
    base_currency: str
    total_income: Decimal
    total_expense: Decimal
    net: Decimal
    transaction_count: int
