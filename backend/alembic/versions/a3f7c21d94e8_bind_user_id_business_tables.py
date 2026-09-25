"""bind user_id across business tables (NOT NULL) + per-user account uniqueness

Revision ID: a3f7c21d94e8
Revises: fe01e14057cf
Create Date: 2026-09-09 14:00:00.000000

Backfill strategy (inspected live DB before writing):
- exactly one user exists (id=1) → all NULL backfills target user 1
- accounts: no duplicate names → safe to add UNIQUE(user_id, name)
  after dropping the legacy global unique on name alone
- transactions: backfilled from ledgers.owner_id (fallback 1)
- balance_adjustments: backfilled from accounts.user_id via account_id (fallback 1)
- categories: all 12 NULL (legacy global) rows duplicated user 1's per-user
  set by name → duplicates deleted (after re-pointing transaction refs);
  remaining NULLs backfilled to 1
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a3f7c21d94e8'
down_revision: Union[str, None] = 'fe01e14057cf'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ── accounts ──────────────────────────────────────────────────────────────
    op.add_column('accounts', sa.Column('user_id', sa.Integer(), nullable=True))
    op.execute("UPDATE accounts SET user_id = 1 WHERE user_id IS NULL")
    op.create_foreign_key('fk_accounts_user_id_users', 'accounts', 'users', ['user_id'], ['id'])
    op.alter_column('accounts', 'user_id', existing_type=sa.Integer(), nullable=False)
    op.create_index(op.f('ix_accounts_user_id'), 'accounts', ['user_id'], unique=False)
    op.drop_constraint('accounts_name_key', 'accounts', type_='unique')
    op.create_unique_constraint('uq_accounts_user_id_name', 'accounts', ['user_id', 'name'])

    # ── categories ────────────────────────────────────────────────────────────
    # Legacy NULL (global) categories duplicate user 1's per-user set by name.
    # user_id was never added by a migration on fresh databases (it pre-existed
    # only on databases from the create_all era) — add it before the re-point
    # statements below, which JOIN on c2.user_id.
    op.add_column('categories', sa.Column('user_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_categories_user_id_users', 'categories', 'users', ['user_id'], ['id'])
    op.create_index(op.f('ix_categories_user_id'), 'categories', ['user_id'], unique=False)
    # Re-point transactions to the user's copy, drop the duplicates, then
    # backfill only names the user does not have yet.
    op.execute(
        "UPDATE transactions t SET category_id = c2.id "
        "FROM categories c JOIN categories c2 ON c2.user_id = 1 AND c2.name = c.name "
        "WHERE t.category_id = c.id AND c.user_id IS NULL AND c2.id <> c.id"
    )
    op.execute(
        "DELETE FROM categories c WHERE c.user_id IS NULL AND EXISTS ("
        "SELECT 1 FROM categories c2 WHERE c2.user_id = 1 AND c2.name = c.name)"
    )
    op.execute("UPDATE categories SET user_id = 1 WHERE user_id IS NULL")
    op.alter_column('categories', 'user_id', existing_type=sa.Integer(), nullable=False)

    # ── transactions ──────────────────────────────────────────────────────────
    op.execute(
        "UPDATE transactions t SET user_id = l.owner_id "
        "FROM ledgers l WHERE t.ledger_id = l.id AND t.user_id IS NULL"
    )
    op.execute("UPDATE transactions SET user_id = 1 WHERE user_id IS NULL")
    op.alter_column('transactions', 'user_id', existing_type=sa.Integer(), nullable=False)

    # ── chat_messages ─────────────────────────────────────────────────────────
    op.execute("UPDATE chat_messages SET user_id = 1 WHERE user_id IS NULL")
    op.alter_column('chat_messages', 'user_id', existing_type=sa.Integer(), nullable=False)

    # ── balance_adjustments ───────────────────────────────────────────────────
    op.add_column('balance_adjustments', sa.Column('user_id', sa.Integer(), nullable=True))
    op.execute(
        "UPDATE balance_adjustments b SET user_id = a.user_id "
        "FROM accounts a WHERE b.account_id = a.id AND b.user_id IS NULL"
    )
    op.execute("UPDATE balance_adjustments SET user_id = 1 WHERE user_id IS NULL")
    op.create_foreign_key('fk_balance_adjustments_user_id_users', 'balance_adjustments', 'users', ['user_id'], ['id'])
    op.alter_column('balance_adjustments', 'user_id', existing_type=sa.Integer(), nullable=False)
    op.create_index(op.f('ix_balance_adjustments_user_id'), 'balance_adjustments', ['user_id'], unique=False)


def downgrade() -> None:
    # ── balance_adjustments ───────────────────────────────────────────────────
    op.drop_index(op.f('ix_balance_adjustments_user_id'), table_name='balance_adjustments')
    op.drop_constraint('fk_balance_adjustments_user_id_users', 'balance_adjustments', type_='foreignkey')
    op.drop_column('balance_adjustments', 'user_id')

    # ── chat_messages (nullable restore) ──────────────────────────────────────
    op.alter_column('chat_messages', 'user_id', existing_type=sa.Integer(), nullable=True)

    # ── transactions (nullable restore) ───────────────────────────────────────
    op.alter_column('transactions', 'user_id', existing_type=sa.Integer(), nullable=True)

    # ── categories (nullable restore) ─────────────────────────────────────────
    op.alter_column('categories', 'user_id', existing_type=sa.Integer(), nullable=True)

    # ── accounts ──────────────────────────────────────────────────────────────
    op.drop_constraint('uq_accounts_user_id_name', 'accounts', type_='unique')
    op.create_unique_constraint('accounts_name_key', 'accounts', ['name'])
    op.drop_index(op.f('ix_accounts_user_id'), table_name='accounts')
    op.drop_constraint('fk_accounts_user_id_users', 'accounts', type_='foreignkey')
    op.drop_column('accounts', 'user_id')
