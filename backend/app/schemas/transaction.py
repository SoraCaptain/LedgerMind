from datetime import datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, field_validator, model_validator

from app.models.transaction import TransactionType


class TransactionCreate(BaseModel):
    type: TransactionType
    category_id: Optional[int] = None
    account_id: int
    to_account_id: Optional[int] = None
    original_amount: Decimal
    currency: str
    exchange_rate: Optional[Decimal] = None  # manual override; auto-fetched if omitted
    notes: Optional[str] = None

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str) -> str:
        if len(v) != 3:
            raise ValueError("Currency must be a 3-letter ISO 4217 code")
        return v.upper()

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
    notes: Optional[str] = None


class TransactionRead(BaseModel):
    id: int
    type: TransactionType
    category_id: Optional[int]
    account_id: int
    to_account_id: Optional[int]
    original_amount: Decimal
    currency: str
    exchange_rate: Optional[Decimal]
    base_amount: Decimal
    base_currency: str
    notes: Optional[str]
    created_at: datetime

    model_config = {"from_attributes": True}


class TransactionSummary(BaseModel):
    base_currency: str
    total_income: Decimal
    total_expense: Decimal
    net: Decimal
    transaction_count: int
