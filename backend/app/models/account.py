import enum
from datetime import datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, String, Enum, DateTime, Text, Integer, Numeric, ForeignKey, UniqueConstraint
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
    # User-managed alternative names ("支付宝" with alias "alipay"), matched
    # case-insensitively by _resolve_account as the LAST tier — a literal
    # name match always wins, so an alias never hijacks a real account name.
    # Seeded defaults carry bilingual aliases (see create_ledger_node).
    aliases: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Card/account number (卡号) for statement auto-match — display plus the
    # reconcile flow's exact-number resolution. Not unique: the same number
    # legally exists on different currencies (HKD + JPY sub-accounts).
    number: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # Off-book account: its funds are not the user's (公司卡/代付…). Txns
    # paying FROM it are excluded from income/expense stats and asset totals
    # by default (include_off_book=true opts in); its own balance still
    # accumulates as a running total of that external source's spending.
    # Python-side default too: SQLite stores the string server_default
    # "false" verbatim (bool('false') is True), flipping every test-created
    # account to off-book. Postgres casts it correctly either way.
    off_book: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Manual display order (per user); NULL = never manually ordered →
    # frontend falls back to alphabetical (pinyin) sort. Set via
    # POST /accounts/reorder, which renumbers ALL of a user's accounts.
    sort_order: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    __table_args__ = (UniqueConstraint("user_id", "name"),)
