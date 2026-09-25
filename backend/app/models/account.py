import enum
from datetime import datetime
from decimal import Decimal

from sqlalchemy import String, Enum, DateTime, Text, Integer, Numeric, ForeignKey, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class AccountType(str, enum.Enum):
    credit_card = "credit_card"
    debit_card = "debit_card"
    alipay = "alipay"
    wechat = "wechat"
    cash = "cash"
    bank = "bank"
    savings_card = "savings_card"
    other = "other"
    investment = "investment"


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    type: Mapped[str] = mapped_column(
        Enum(AccountType, native_enum=False, length=20), nullable=False
    )
    default_currency: Mapped[str] = mapped_column(
        String(3), nullable=False, server_default="CNY"
    )
    balance: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Manual display order (per user); NULL = never manually ordered →
    # frontend falls back to alphabetical (pinyin) sort. Set via
    # POST /accounts/reorder, which renumbers ALL of a user's accounts.
    sort_order: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    __table_args__ = (UniqueConstraint("user_id", "name"),)
