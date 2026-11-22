"""Scheduled (recurring) transaction rules — auto-recorded when due.

A rule pins what gets recorded (type/amount/currency/account/ledger/category/
title, plus to_account/to_amount for transfers) and the recurrence anchor;
`next_due` is server-derived from the anchor (see services/scheduled_txn.py
— occurrences are recomputed from start_date, never iterated, so month-end
clamping does not drift). `to_currency` is a VALIDATION snapshot only: the
recorded txn derives to_currency from the to-account at fire time, and a
drift between the two structurally skips the occurrence (last_error).
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    CheckConstraint, Date, DateTime, ForeignKey, Integer, Numeric, String,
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
    # expense | income | transfer — transfers carry a to_account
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
    # ── transfer-only fields (DB shape pinned by the checks below) ──
    to_account_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("accounts.id"), nullable=True
    )
    # fixed received amount (to-account currency); cross-currency transfer
    # rules REQUIRE it — a recurring transfer is a fixed-amount stream
    to_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 4), nullable=True)
    # validation snapshot of the to-account currency at rule time; the
    # recorded txn's to_currency is derived fresh at each fire
    to_currency: Mapped[Optional[str]] = mapped_column(String(3), nullable=True)
    # why the last occurrence was structurally skipped (account currency
    # drift); cleared on the next successful record or any edit
    last_error: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    user = relationship("User")
    ledger = relationship("Ledger")
    account = relationship("Account", foreign_keys=[account_id])
    category = relationship("Category")
    to_account = relationship("Account", foreign_keys=[to_account_id])

    __table_args__ = (
        CheckConstraint(
            "(type = 'transfer' AND to_account_id IS NOT NULL) "
            "OR (type <> 'transfer' AND to_account_id IS NULL)",
            name="ck_scheduled_transfer_shape",
        ),
        CheckConstraint(
            "(type = 'transfer' AND to_amount IS NOT NULL AND to_currency IS NOT NULL) "
            "OR (to_amount IS NULL AND to_currency IS NULL)",
            name="ck_scheduled_to_amount_pair",
        ),
    )
