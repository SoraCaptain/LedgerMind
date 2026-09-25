"""Adjustment txns leave the ledger (ledger_id nullable for type=adjustment)

Balance adjustments are account-scoped corrections denominated in the
account's own currency (no conversion), so stamping them with the *active*
ledger was arbitrary and leaked user session state into history. This
migration makes ``transactions.ledger_id`` nullable, NULLs it for existing
adjustment rows, and pins the invariant with a check constraint:
adjustments must have no ledger, every other type must have one.

Revision ID: f3b8c2d94e01
Revises: a7d3e9f1c2b4
Create Date: 2025-01-24
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "f3b8c2d94e01"
down_revision = "a7d3e9f1c2b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "transactions", "ledger_id",
        existing_type=sa.Integer(), nullable=True,
    )
    # Existing adjustments no longer belong to any ledger
    op.execute("UPDATE transactions SET ledger_id = NULL WHERE type = 'adjustment'")
    op.create_check_constraint(
        "ck_transactions_ledger_scope",
        "transactions",
        "(type = 'adjustment' AND ledger_id IS NULL) "
        "OR (type <> 'adjustment' AND ledger_id IS NOT NULL)",
    )


def downgrade() -> None:
    # Best effort: re-stamp adjustments with their owner's active (or first)
    # ledger so the NOT NULL constraint can be restored.
    op.execute(
        """
        UPDATE transactions t
        SET ledger_id = (
            SELECT COALESCE(u.last_ledger_id,
                           (SELECT MIN(l.id) FROM ledgers l WHERE l.owner_id = t.user_id))
            FROM users u WHERE u.id = t.user_id
        )
        WHERE t.type = 'adjustment' AND t.ledger_id IS NULL
        """
    )
    op.drop_constraint("ck_transactions_ledger_scope", "transactions", type_="check")
    op.alter_column(
        "transactions", "ledger_id",
        existing_type=sa.Integer(), nullable=False,
    )
