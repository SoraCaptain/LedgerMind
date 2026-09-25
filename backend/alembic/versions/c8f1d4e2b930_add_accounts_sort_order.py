"""add accounts.sort_order

Revision ID: c8f1d4e2b930
Revises: a3f7c21d94e8
Create Date: 2026-07-29 10:00:00.000000

Nullable column, no backfill: NULL means "never manually ordered", which the
frontend resolves to the alphabetical (pinyin) default. Orders are written
exclusively via POST /accounts/reorder.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "c8f1d4e2b930"
down_revision: Union[str, None] = "a3f7c21d94e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("accounts", sa.Column("sort_order", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("accounts", "sort_order")
