import enum
from datetime import datetime
from typing import Optional

from sqlalchemy import JSON, String, Enum, DateTime, Integer, ForeignKey, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class CategoryType(str, enum.Enum):
    expense = "expense"
    income = "income"
    transfer = "transfer"
    adjustment = "adjustment"


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    type: Mapped[str] = mapped_column(
        Enum(CategoryType, native_enum=False, length=20), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    # User-managed alternative names, matched case-insensitively after the
    # literal name — mirrors accounts.aliases. The ledger-import flow
    # persists confirmed source-category mappings here (e.g. 团团's 蔬菜 →
    # the user's 餐饮) so re-imports resolve without asking again.
    aliases: Mapped[list | None] = mapped_column(JSON, nullable=True)

    __table_args__ = (UniqueConstraint("user_id", "name"),)
