from datetime import datetime
from typing import Optional

from pydantic import BaseModel

from app.models.category import CategoryType


class CategoryBase(BaseModel):
    name: str
    type: CategoryType


class CategoryCreate(CategoryBase):
    # user_id is NOT accepted from clients — identity comes from the Bearer
    # token; a stray user_id in the body is ignored (pydantic extra="ignore")
    pass


class CategoryUpdate(BaseModel):
    name: Optional[str] = None
    type: Optional[CategoryType] = None


class CategoryRead(CategoryBase):
    id: int
    user_id: Optional[int] = None
    created_at: datetime

    model_config = {"from_attributes": True}
