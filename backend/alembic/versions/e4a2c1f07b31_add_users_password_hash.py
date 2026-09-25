"""add users.password_hash

Revision ID: e4a2c1f07b31
Revises: b8e5dc879208
Create Date: 2026-07-30 09:00:00.000000

Nullable bcrypt hash column. NULL = Signal-only user with no web password
(auto-created via webhook); never stores plaintext.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "e4a2c1f07b31"
down_revision: Union[str, None] = "b8e5dc879208"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("password_hash", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "password_hash")
