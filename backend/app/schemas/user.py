from datetime import datetime
from typing import Optional

from pydantic import BaseModel


class UserCreate(BaseModel):
    phone: str
    name: Optional[str] = None
    base_currency: str = "HKD"

    class ConfigDict:
        extra = "ignore"


class UserRead(BaseModel):
    id: int
    phone: str
    name: Optional[str] = None
    avatar: Optional[str] = None
    base_currency: str
    last_ledger_id: Optional[int] = None
    created_at: datetime

    model_config = {"from_attributes": True}
