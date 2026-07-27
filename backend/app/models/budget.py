"""Budget models — per-ledger monthly budget with per-category limits and alerts."""

from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    Column, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.database import Base


class Budget(Base):
    __tablename__ = "budgets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    ledger_id: Mapped[int] = mapped_column(Integer, ForeignKey("ledgers.id"), nullable=False, index=True)
    period: Mapped[str] = mapped_column(String(6), nullable=False)  # yyyymm
    total_limit: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 4), nullable=True)
    per_category_limits = Column(JSON, nullable=True)  # {"饮食": 5000, "交通": 1000, ...}

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    # relationships
    user = relationship("User", backref="budgets")
    ledger = relationship("Ledger", backref="budgets")

    __table_args__ = (
        UniqueConstraint("user_id", "ledger_id", "period", name="uq_budget_user_ledger_period"),
    )


class BudgetAlert(Base):
    """Records when an overspend alert was sent, so we don't spam the same category in 24h."""

    __tablename__ = "budget_alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    ledger_id: Mapped[int] = mapped_column(Integer, ForeignKey("ledgers.id"), nullable=False, index=True)
    period: Mapped[str] = mapped_column(String(6), nullable=False)  # yyyymm
    category: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    used_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    limit_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    alerted_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    user = relationship("User", backref="budget_alerts")
    ledger = relationship("Ledger", backref="budget_alerts")
