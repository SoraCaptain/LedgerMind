"""Scheduled (recurring) transaction rules — auto-recorded when due.

A rule pins what gets recorded (type/amount/currency/account/ledger/category/
title) plus the recurrence anchor; `next_due` is server-derived from the
anchor (see services/scheduled_txn.py — occurrences are recomputed from
start_date, never iterated, so month-end clamping does not drift).
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    Date, DateTime, ForeignKey, Integer, Numeric, String,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.database import Base


class ScheduledTxn(Base):
    __tablename__ = "scheduled_txns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    ledger_id: Mapped[int] = mapped_column(Integer, ForeignKey("ledgers.id"), nullable=False, index=True)
    account_id: Mapped[int] = mapped_column(Integer, ForeignKey("accounts.id"), nullable=False, index=True)
    category_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("categories.id"), nullable=True
    )
    # expense | income — recurring transfers are out of scope
    type: Mapped[str] = mapped_column(String(10), nullable=False, default="expense")
    title: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    # daily | weekly | monthly | quarterly | yearly
    frequency: Mapped[str] = mapped_column(String(10), nullable=False, default="monthly")
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    # recurrence anchor (the user-specified 記賬日); occurrences are derived
    # from it, clamped per month, strictly-after-today for the first fire
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    next_due: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    user = relationship("User")
    ledger = relationship("Ledger")
    account = relationship("Account")
    category = relationship("Category")
