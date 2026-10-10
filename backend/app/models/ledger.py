from datetime import datetime

from sqlalchemy import JSON, String, DateTime, Integer, ForeignKey, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class Ledger(Base):
    __tablename__ = "ledgers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    owner_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)  # immutable after creation
    # User-managed alternative names, matched case-insensitively after the
    # literal name — mirrors accounts/categories aliases. The ledger-import
    # flow persists confirmed source-ledger mappings here (e.g. 团团's
    # 「202512 关东」 onto the user's same-named travel ledger).
    aliases: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    __table_args__ = (UniqueConstraint("owner_id", "name"),)
