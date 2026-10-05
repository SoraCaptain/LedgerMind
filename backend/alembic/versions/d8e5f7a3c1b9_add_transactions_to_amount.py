"""Add transactions.to_amount / to_currency (cross-currency transfer destination)

Revision ID: d8e5f7a3c1b9
Revises: c5d9e3f2a1b7
Create Date: 2026-10-30

Both columns nullable; existing rows keep NULL (inbound transfer amounts keep
being derived from original/base by transaction_flows).
"""
from alembic import op
import sqlalchemy as sa

revision = 'd8e5f7a3c1b9'
down_revision = 'c5d9e3f2a1b7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('transactions', sa.Column('to_amount', sa.Numeric(18, 4), nullable=True))
    op.add_column('transactions', sa.Column('to_currency', sa.String(3), nullable=True))


def downgrade() -> None:
    op.drop_column('transactions', 'to_currency')
    op.drop_column('transactions', 'to_amount')
