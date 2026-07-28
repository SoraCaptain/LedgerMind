"""add_savings_card_account_type

Revision ID: 65cadafd060e
Revises: 64192e8574b7
Create Date: 2026-07-28 22:33:23.068082

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "65cadafd060e"
down_revision: Union[str, None] = "64192e8574b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    dialect = conn.dialect.name
    if dialect != "postgresql":
        return

    # Fix non-conforming account types before adding the constraint
    conn.execute(
        sa.text("""
            UPDATE accounts
            SET type = CASE type
                WHEN 'card' THEN 'credit_card'
                WHEN 'credit' THEN 'credit_card'
                WHEN 'debit' THEN 'debit_card'
                WHEN 'savings' THEN 'savings_card'
                WHEN 'invest' THEN 'investment'
                WHEN 'saving' THEN 'savings_card'
                ELSE type
            END
            WHERE type NOT IN (
                'credit_card', 'debit_card', 'alipay', 'wechat',
                'cash', 'bank', 'savings_card', 'investment', 'other'
            )
        """),
    )

    # Find the existing CHECK constraint on accounts.type
    row = conn.execute(
        sa.text("""
            SELECT conname FROM pg_constraint
            WHERE conrelid = 'accounts'::regclass
              AND contype = 'c'
              AND pg_get_constraintdef(oid) LIKE '%type%'
            LIMIT 1
        """),
    ).fetchone()

    if row is not None:
        constraint_name = row[0]
        op.drop_constraint(constraint_name, "accounts", type_="check")

    # Add new CHECK constraint with all enum values including savings_card
    op.create_check_constraint(
        "accounts_type_check",
        "accounts",
        "type IN ('credit_card', 'debit_card', 'alipay', 'wechat', 'cash', 'bank', 'savings_card', 'investment', 'other')",
    )


def downgrade() -> None:
    conn = op.get_bind()
    dialect = conn.dialect.name
    if dialect != "postgresql":
        return

    op.drop_constraint("accounts_type_check", "accounts", type_="check")
    op.create_check_constraint(
        "accounts_type_check",
        "accounts",
        "type IN ('credit_card', 'debit_card', 'alipay', 'wechat', 'cash', 'bank', 'other')",
    )
