"""sync transactions table to model

Revision ID: cea356876c28
Revises: 65cadafd060e
Create Date: 2026-08-11 14:09:58.274302

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'cea356876c28'
down_revision: Union[str, None] = '65cadafd060e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # user_id is nullable in the model; ledger_id must be backfilled before
    # the NOT NULL constraint is applied (existing rows have neither column).
    op.add_column('transactions', sa.Column('user_id', sa.Integer(), nullable=True))
    op.add_column('transactions', sa.Column('ledger_id', sa.Integer(), nullable=True))
    op.add_column('transactions', sa.Column('foreign_currency', sa.String(length=3), nullable=True))
    op.add_column('transactions', sa.Column('foreign_currency_rate', sa.Numeric(precision=18, scale=6), nullable=True))
    op.add_column('transactions', sa.Column('title', sa.String(length=120), nullable=True))
    op.add_column('transactions', sa.Column('description', sa.Text(), nullable=True))
    op.add_column('transactions', sa.Column('merchant', sa.String(length=120), nullable=True))
    op.add_column('transactions', sa.Column('item_lines', sa.JSON(), nullable=True))

    # Backfill existing rows to the first user's active ledger
    op.execute(
        """
        UPDATE transactions
        SET ledger_id = COALESCE(
                (SELECT last_ledger_id FROM users WHERE last_ledger_id IS NOT NULL LIMIT 1),
                (SELECT id FROM ledgers LIMIT 1)
            ),
            user_id = (SELECT id FROM users ORDER BY id LIMIT 1)
        WHERE ledger_id IS NULL
        """
    )

    op.create_index(op.f('ix_transactions_ledger_id'), 'transactions', ['ledger_id'], unique=False)
    op.create_index(op.f('ix_transactions_user_id'), 'transactions', ['user_id'], unique=False)
    op.create_foreign_key('fk_transactions_ledger_id', 'transactions', 'ledgers', ['ledger_id'], ['id'])
    op.create_foreign_key('fk_transactions_user_id', 'transactions', 'users', ['user_id'], ['id'])
    op.alter_column('transactions', 'ledger_id', nullable=False)


def downgrade() -> None:
    op.drop_constraint('fk_transactions_user_id', 'transactions', type_='foreignkey')
    op.drop_constraint('fk_transactions_ledger_id', 'transactions', type_='foreignkey')
    op.drop_index(op.f('ix_transactions_user_id'), table_name='transactions')
    op.drop_index(op.f('ix_transactions_ledger_id'), table_name='transactions')
    op.drop_column('transactions', 'item_lines')
    op.drop_column('transactions', 'merchant')
    op.drop_column('transactions', 'description')
    op.drop_column('transactions', 'title')
    op.drop_column('transactions', 'foreign_currency_rate')
    op.drop_column('transactions', 'foreign_currency')
    op.drop_column('transactions', 'ledger_id')
    op.drop_column('transactions', 'user_id')
