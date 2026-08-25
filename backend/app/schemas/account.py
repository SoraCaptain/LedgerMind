from datetime import datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, field_validator

from app.models.account import AccountType


class AccountBase(BaseModel):
    name: str
    type: AccountType
    default_currency: str = "CNY"
    balance: Decimal = Decimal("0.00")
    notes: Optional[str] = None

    @field_validator("default_currency")
    @classmethod
    def validate_currency(cls, v: str) -> str:
        if len(v) != 3:
            raise ValueError("Currency must be a 3-letter ISO 4217 code")
        return v.upper()


class AccountCreate(AccountBase):
    pass


class AccountUpdate(BaseModel):
    name: Optional[str] = None
    type: Optional[AccountType] = None
    default_currency: Optional[str] = None
    notes: Optional[str] = None

    @field_validator("default_currency")
    @classmethod
    def validate_currency(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and len(v) != 3:
            raise ValueError("Currency must be a 3-letter ISO 4217 code")
        return v.upper() if v else v


class AccountRead(AccountBase):
    id: int
    created_at: datetime

    model_config = {"from_attributes": True}

    @field_validator("default_currency")
    @classmethod
    def validate_currency(cls, v: str) -> str:
        # Same name as AccountBase's validator → overrides it. The read path
        # must tolerate legacy/dirty rows (e.g. '' written by the agent path
        # before validation existed) without failing the whole list.
        return v.upper() if len(v) == 3 else v
