"""User profile — LLM-summarized long-term spending portrait (L2 memory).

One row per user, regenerated from transaction history (never hand-edited):
prose summary injected into the classifier prompt alongside the deterministic
habit line (services/suggestions.py). Staleness/refresh policy lives in
services/user_profile.py.
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class UserProfile(Base):
    __tablename__ = "user_profiles"

    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), primary_key=True, index=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)
