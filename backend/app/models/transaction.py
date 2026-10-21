import enum
from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    Boolean, String, Enum, DateTime, Numeric, Text, ForeignKey, Integer, JSON,
    CheckConstraint, false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class TransactionType(str, enum.Enum):
    expense = "expense"
    income = "income"
    transfer = "transfer"
    # Balance-adjustment diff txn: signed original/base amount, excluded from
    # income/expense stats; counted in account balance via transaction_flows.
    adjustment = "adjustment"
    # Nets against its original expense (refunded_txn_id): never counted as
    # income; stats subtract it from expense totals (net = fee + unrefunded).
    refund = "refund"
    # 代购垫付 (proxy purchase advance): balance outflow, gross NEVER in
    # expense stats; once closed (认赔, proxy_closed), its shortfall against
    # repayments restates into the advance month's expense (services/proxy).
    proxy_out = "proxy_out"
    # 代购回款 (proxy repayment): balance inflow, gross NEVER in income
    # stats; only the surplus over its linked advance (proxy_txn_id) counts
    # as income, attributed to the crossing repayment leg.
    proxy_in = "proxy_in"


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    type: Mapped[str] = mapped_column(
        Enum(TransactionType, native_enum=False, length=20), nullable=False
    )
    # ── ownership & ledger scope ──
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    # NULL for adjustments: a balance adjustment is account-scoped (account
    # currency, no conversion) and belongs to no ledger — see the check
    # constraint below. Every other type must carry its ledger.
    ledger_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("ledgers.id"), nullable=True, index=True
    )
    # ── relationships (existing) ──
    category_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("categories.id"), nullable=True
    )
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("accounts.id"), nullable=False
    )
    to_account_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("accounts.id"), nullable=True
    )
    # Actual amount received by to_account for a cross-currency transfer, in
    # to_currency (snapshot); NULL otherwise — flows derives the inbound side.
    to_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 4), nullable=True)
    to_currency: Mapped[Optional[str]] = mapped_column(String(3), nullable=True)
    # The original expense a refund nets against — refund type only, immutable
    # (refunds are created/deleted, never re-linked by PUT)
    refunded_txn_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("transactions.id", name="fk_transactions_refunded_txn_id"),
        nullable=True, index=True,
    )
    # The proxy_out advance this proxy_in repayment settles against —
    # proxy_in type only, immutable (created/deleted, never re-linked)
    proxy_txn_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("transactions.id", name="fk_transactions_proxy_txn_id"),
        nullable=True, index=True,
    )
    # 坏账实现标记 (design PROXY_DESIGN §5.1): TRUE only on proxy_out — the
    # user has given up on the shortfall, which then restates into the
    # advance month's expense. Stats are stateless derivations, so reopening
    # (FALSE again) just recomputes.
    proxy_closed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    # ── money ──
    original_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    exchange_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)  # NULL when currency==ledger.currency
    base_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    # ── cross-currency markers (NEW, nullable; NULL when currency == ledger.currency) ──
    foreign_currency: Mapped[Optional[str]] = mapped_column(String(3), nullable=True)
    foreign_currency_rate: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    # ── description (NEW) ──
    title: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    merchant: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    item_lines: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)  # [{name, qty?, unit_price?, total?, category?}]
    # ── existing misc ──
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    # ── actual occurrence time of the transaction (may be a past date when
    #    backfilled, e.g. recording Tuesday's lunch today); defaults to now ──
    txn_date: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    # relationships
    category = relationship("Category", foreign_keys=[category_id])
    account = relationship("Account", foreign_keys=[account_id])
    to_account = relationship("Account", foreign_keys=[to_account_id])
    ledger = relationship("Ledger", foreign_keys=[ledger_id])
    refunded_txn = relationship("Transaction", remote_side=[id], foreign_keys=[refunded_txn_id])
    proxy_txn = relationship("Transaction", remote_side=[id], foreign_keys=[proxy_txn_id])

    __table_args__ = (
        CheckConstraint(
            "(type = 'adjustment' AND ledger_id IS NULL) "
            "OR (type <> 'adjustment' AND ledger_id IS NOT NULL)",
            name="ck_transactions_ledger_scope",
        ),
        CheckConstraint(
            "(type = 'refund' AND refunded_txn_id IS NOT NULL) "
            "OR (type <> 'refund' AND refunded_txn_id IS NULL)",
            name="ck_transactions_refund_link",
        ),
        CheckConstraint(
            "(type = 'proxy_in' AND proxy_txn_id IS NOT NULL) "
            "OR (type <> 'proxy_in' AND proxy_txn_id IS NULL)",
            name="ck_transactions_proxy_link",
        ),
        CheckConstraint(
            "proxy_closed = FALSE OR type = 'proxy_out'",
            name="ck_transactions_proxy_closed",
        ),
    )
