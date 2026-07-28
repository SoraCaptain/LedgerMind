"""add balance_adjustments table

Revision ID: 64192e8574b7
Revises: 3b06fc767226
Create Date: 2026-07-28 17:05:54.308346

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '64192e8574b7'
down_revision: Union[str, None] = '3b06fc767226'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'balance_adjustments',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('account_id', sa.Integer(), nullable=False),
        sa.Column('amount', sa.Numeric(precision=12, scale=2), nullable=False, comment='Positive=increase, negative=decrease'),
        sa.Column('previous_balance', sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column('new_balance', sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('adjusted_by', sa.String(100), nullable=True, comment="e.g. username, phone, or 'system'"),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['account_id'], ['accounts.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_balance_adjustments_account_id'), 'balance_adjustments', ['account_id'], unique=False)
    op.create_index(op.f('ix_balance_adjustments_id'), 'balance_adjustments', ['id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_balance_adjustments_id'), table_name='balance_adjustments')
    op.drop_index(op.f('ix_balance_adjustments_account_id'), table_name='balance_adjustments')
    op.drop_table('balance_adjustments')
