"""Transaction image attachments (1-3 optional photos per txn)."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class TxnAttachment(Base):
    __tablename__ = "txn_attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    txn_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("transactions.id"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    # display order among the txn's images, 1..MAX_ATTACHMENTS (app-enforced)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # opaque storage key — the on-disk layout (bucketed dirs, .thumb variant)
    # is owned by services.attachment_storage; never expose paths to clients
    storage_key: Mapped[str] = mapped_column(String(64), nullable=False)
    orig_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    mime: Mapped[str] = mapped_column(String(20), nullable=False, default="image/jpeg")
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        # one slot per position — pairs with the app-level ≤3 check
        UniqueConstraint("txn_id", "sort_order", name="uq_txn_attachment_slot"),
    )
