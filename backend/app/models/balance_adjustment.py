"""Balance adjustment audit log — records every manual balance change."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class BalanceAdjustment(Base):
    __tablename__ = "balance_adjustments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("accounts.id"), nullable=False, index=True
    )
    amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, comment="Positive=increase, negative=decrease"
    )
    previous_balance: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False
    )
    new_balance: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    adjusted_by: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="e.g. username, phone, or 'system'"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=datetime.utcnow
    )
