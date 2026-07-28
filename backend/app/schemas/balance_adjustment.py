from datetime import datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel


class BalanceAdjustmentCreate(BaseModel):
    amount: Decimal
    reason: Optional[str] = None


class BalanceAdjustmentRead(BaseModel):
    id: int
    account_id: int
    amount: Decimal
    previous_balance: Decimal
    new_balance: Decimal
    reason: Optional[str] = None
    adjusted_by: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}
