"""add proxy txn types: proxy_txn_id link, proxy_closed, checks

Revision ID: f2dd8380af53
Revises: c5e9a2f7d4b1
Create Date: 2026-10-15 15:40:00.000000

PROXY_DESIGN.md Slice 1 — mirror of 62dc40a7ddac (refund): additive columns
plus check constraints; the type column itself is a VARCHAR (native_enum=False)
so new enum values need no datatype change.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f2dd8380af53'
down_revision: Union[str, None] = 'c5e9a2f7d4b1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('transactions', sa.Column('proxy_txn_id', sa.Integer(), nullable=True))
    op.create_index(op.f('ix_transactions_proxy_txn_id'), 'transactions', ['proxy_txn_id'], unique=False)
    op.create_foreign_key('fk_transactions_proxy_txn_id', 'transactions', 'transactions', ['proxy_txn_id'], ['id'])
    op.add_column('transactions', sa.Column(
        'proxy_closed', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_check_constraint(
        "ck_transactions_proxy_link", "transactions",
        "(type = 'proxy_in' AND proxy_txn_id IS NOT NULL) "
        "OR (type <> 'proxy_in' AND proxy_txn_id IS NULL)",
    )
    op.create_check_constraint(
        "ck_transactions_proxy_closed", "transactions",
        "proxy_closed = FALSE OR type = 'proxy_out'",
    )


def downgrade() -> None:
    op.drop_constraint("ck_transactions_proxy_closed", "transactions", type_='check')
    op.drop_constraint("ck_transactions_proxy_link", "transactions", type_='check')
    op.drop_column('transactions', 'proxy_closed')
    op.drop_constraint("fk_transactions_proxy_txn_id", "transactions", type_='foreignkey')
    op.drop_index(op.f('ix_transactions_proxy_txn_id'), table_name='transactions')
    op.drop_column('transactions', 'proxy_txn_id')
