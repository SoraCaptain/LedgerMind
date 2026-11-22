"""Scheduled (recurring) txn rule schemas — CRUD surface of /scheduled."""

from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel, Field, field_validator

from app.services.scheduled_txn import FREQUENCIES


class ScheduledCreate(BaseModel):
    # user_id is NOT accepted from clients — identity comes from the Bearer
    # token (pydantic's default extra="ignore" drops a stray body user_id)
    type: str = Field(default="expense", pattern=r"^(expense|income)$")
    amount: float = Field(gt=0)
    currency: str = Field(min_length=3, max_length=3)
    frequency: str = Field(default="monthly")
    account_id: int
    ledger_id: int
    category_id: Optional[int] = None
    title: Optional[str] = Field(default=None, max_length=120)
    start_date: Optional[date] = None   # recurrence anchor; None → today

    @field_validator("currency")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()

    @field_validator("frequency")
    @classmethod
    def _frequency(cls, v: str) -> str:
        if v not in FREQUENCIES:
            raise ValueError(f"frequency must be one of {FREQUENCIES}")
        return v


class ScheduledUpdate(BaseModel):
    """Partial update — only the fields present are changed. Changing
    frequency or start_date re-derives next_due from the new anchor."""
    type: Optional[str] = Field(default=None, pattern=r"^(expense|income)$")
    amount: Optional[float] = Field(default=None, gt=0)
    currency: Optional[str] = Field(default=None, min_length=3, max_length=3)
    frequency: Optional[str] = None
    account_id: Optional[int] = None
    ledger_id: Optional[int] = None
    category_id: Optional[int] = None
    title: Optional[str] = Field(default=None, max_length=120)
    start_date: Optional[date] = None

    @field_validator("currency")
    @classmethod
    def _upper(cls, v: Optional[str]) -> Optional[str]:
        return v.upper() if v else v

    @field_validator("frequency")
    @classmethod
    def _frequency(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in FREQUENCIES:
            raise ValueError(f"frequency must be one of {FREQUENCIES}")
        return v


class ScheduledRead(BaseModel):
    id: int
    user_id: int
    ledger_id: int
    account_id: int
    category_id: Optional[int] = None
    type: str
    title: Optional[str] = None
    frequency: str
    amount: float
    currency: str
    start_date: date
    next_due: date
    created_at: datetime
    updated_at: datetime
    # display joins (resolved server-side)
    account_name: Optional[str] = None
    ledger_name: Optional[str] = None
    category_name: Optional[str] = None

    model_config = {"from_attributes": True}
