"""add transactions.txn_date (actual occurrence time)

Revision ID: b8e5dc879208
Revises: c8f1d4e2b930
Create Date: 2026-08-12 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b8e5dc879208'
down_revision: Union[str, None] = 'c8f1d4e2b930'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Actual occurrence time of the transaction; existing rows never specified
    # one, so they are backfilled from created_at (the record-entry time).
    op.add_column('transactions', sa.Column('txn_date', sa.DateTime(), nullable=True))
    op.execute("UPDATE transactions SET txn_date = created_at")
    op.alter_column('transactions', 'txn_date', existing_type=sa.DateTime(), nullable=False)
    op.create_index(op.f('ix_transactions_txn_date'), 'transactions', ['txn_date'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_transactions_txn_date'), table_name='transactions')
    op.drop_column('transactions', 'txn_date')
