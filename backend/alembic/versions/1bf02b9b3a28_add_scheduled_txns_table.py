"""add scheduled_txns table

Revision ID: 1bf02b9b3a28
Revises: f2dd8380af53
Create Date: 2026-11-22 12:11:53.739250

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '1bf02b9b3a28'
down_revision: Union[str, None] = 'f2dd8380af53'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "scheduled_txns",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=True),
        sa.Column("type", sa.String(length=10), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=True),
        sa.Column("frequency", sa.String(length=10), nullable=False),
        sa.Column("amount", sa.Numeric(precision=18, scale=4), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("next_due", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["ledger_id"], ["ledgers.id"]),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"]),
        sa.ForeignKeyConstraint(["category_id"], ["categories.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_scheduled_txns_id"), "scheduled_txns", ["id"], unique=False)
    op.create_index(op.f("ix_scheduled_txns_user_id"), "scheduled_txns", ["user_id"], unique=False)
    op.create_index(op.f("ix_scheduled_txns_ledger_id"), "scheduled_txns", ["ledger_id"], unique=False)
    op.create_index(op.f("ix_scheduled_txns_account_id"), "scheduled_txns", ["account_id"], unique=False)
    op.create_index(op.f("ix_scheduled_txns_next_due"), "scheduled_txns", ["next_due"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_scheduled_txns_next_due"), table_name="scheduled_txns")
    op.drop_index(op.f("ix_scheduled_txns_account_id"), table_name="scheduled_txns")
    op.drop_index(op.f("ix_scheduled_txns_ledger_id"), table_name="scheduled_txns")
    op.drop_index(op.f("ix_scheduled_txns_user_id"), table_name="scheduled_txns")
    op.drop_index(op.f("ix_scheduled_txns_id"), table_name="scheduled_txns")
    op.drop_table("scheduled_txns")
