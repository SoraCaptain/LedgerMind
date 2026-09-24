from datetime import datetime
from typing import Optional

from pydantic import BaseModel, field_validator


class LedgerCreate(BaseModel):
    name: str
    currency: str

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str) -> str:
        if len(v) != 3:
            raise ValueError("Currency must be a 3-letter ISO 4217 code")
        return v.upper()


class LedgerUpdate(BaseModel):
    """Rename payload. Currency is immutable: it is accepted only when unchanged."""
    name: str
    currency: Optional[str] = None

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        if len(v) != 3:
            raise ValueError("Currency must be a 3-letter ISO 4217 code")
        return v.upper()


class LedgerRead(BaseModel):
    id: int
    owner_id: int
    name: str
    currency: str
    created_at: datetime

    model_config = {"from_attributes": True}


class LedgerSwitch(BaseModel):
    """Payload to switch the active ledger for a user."""
    ledger_id: int
