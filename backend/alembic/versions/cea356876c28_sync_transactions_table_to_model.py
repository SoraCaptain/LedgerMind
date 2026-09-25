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
    # ── users / ledgers were never created by any migration ──────────────────
    # They only existed via Base.metadata.create_all() at app startup, so a
    # fresh database running `alembic upgrade head` crashed at the backfill
    # below (relation "users" does not exist). Create them idempotently —
    # a no-op on databases that already have them. password_hash is added
    # later by e4a2c1f07b31.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id serial NOT NULL PRIMARY KEY,
            phone varchar(50) NOT NULL,
            name varchar(100),
            base_currency varchar(3) NOT NULL DEFAULT 'HKD',
            last_ledger_id integer,
            created_at timestamp without time zone NOT NULL
        )
        """
    )
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_phone ON users (phone)")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS ledgers (
            id serial NOT NULL PRIMARY KEY,
            owner_id integer NOT NULL REFERENCES users(id),
            name varchar(100) NOT NULL,
            currency varchar(3) NOT NULL,
            created_at timestamp without time zone NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_ledgers_owner_id ON ledgers (owner_id)")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_ledgers_owner_id_name"
        " ON ledgers (owner_id, name)"
    )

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
