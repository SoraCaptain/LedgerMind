from datetime import datetime
from typing import Optional

from sqlalchemy import String, DateTime, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


PASSWORD_HASH_MAXLEN = 255


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    phone: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)
    # bcrypt hash (never plaintext). NULL for Signal-only users who never set a password.
    password_hash: Mapped[Optional[str]] = mapped_column(String(PASSWORD_HASH_MAXLEN), nullable=True)
    name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    base_currency: Mapped[str] = mapped_column(String(3), default="HKD", server_default="HKD", nullable=False)
    last_ledger_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # soft ref → ledgers.id
    # URL path of the uploaded avatar image (/api/v1/upload/<sha>.jpeg); NULL → letter avatar
    avatar: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
