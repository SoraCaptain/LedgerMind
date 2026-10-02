from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class BudgetBase(BaseModel):
    period: str = Field(pattern=r"^\d{6}$", description="Budget period in YYYYMM format")
    total_limit: Optional[float] = None
    per_category_limits: Optional[dict[str, float]] = None


class BudgetCreate(BudgetBase):
    # user_id is NOT accepted from clients — identity comes from the Bearer
    # token (a stray user_id in the body is ignored by pydantic's default
    # extra="ignore" behavior)
    ledger_id: int


class BudgetRead(BudgetBase):
    id: int
    user_id: int
    ledger_id: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
