"""add refund txn type: refunded_txn_id link and check

Revision ID: 62dc40a7ddac
Revises: c3f8d2e4a9b6
Create Date: 2026-10-14 13:31:00.612299

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '62dc40a7ddac'
down_revision: Union[str, None] = 'c3f8d2e4a9b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('transactions', sa.Column('refunded_txn_id', sa.Integer(), nullable=True))
    op.create_index(op.f('ix_transactions_refunded_txn_id'), 'transactions', ['refunded_txn_id'], unique=False)
    op.create_foreign_key('fk_transactions_refunded_txn_id', 'transactions', 'transactions', ['refunded_txn_id'], ['id'])
    op.create_check_constraint(
        "ck_transactions_refund_link", "transactions",
        "(type = 'refund' AND refunded_txn_id IS NOT NULL) "
        "OR (type <> 'refund' AND refunded_txn_id IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_transactions_refund_link", "transactions", type_='check')
    op.drop_constraint("fk_transactions_refunded_txn_id", "transactions", type_='foreignkey')
    op.drop_index(op.f('ix_transactions_refunded_txn_id'), table_name='transactions')
    op.drop_column('transactions', 'refunded_txn_id')
