"""scheduled transfers: to_account, to_amount/to_currency, last_error

Revision ID: d8c4a2f6b9e1
Revises: 1bf02b9b3a28
Create Date: 2026-11-22 20:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd8c4a2f6b9e1'
down_revision: Union[str, None] = '1bf02b9b3a28'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("scheduled_txns", sa.Column("to_account_id", sa.Integer(), nullable=True))
    op.add_column("scheduled_txns", sa.Column("to_amount", sa.Numeric(precision=18, scale=4), nullable=True))
    op.add_column("scheduled_txns", sa.Column("to_currency", sa.String(length=3), nullable=True))
    op.add_column("scheduled_txns", sa.Column("last_error", sa.String(length=200), nullable=True))
    op.create_foreign_key(
        "fk_scheduled_txns_to_account_id", "scheduled_txns", "accounts",
        ["to_account_id"], ["id"],
    )
    op.create_check_constraint(
        "ck_scheduled_transfer_shape", "scheduled_txns",
        "(type = 'transfer' AND to_account_id IS NOT NULL) "
        "OR (type <> 'transfer' AND to_account_id IS NULL)",
    )
    op.create_check_constraint(
        "ck_scheduled_to_amount_pair", "scheduled_txns",
        "(type = 'transfer' AND to_amount IS NOT NULL AND to_currency IS NOT NULL) "
        "OR (to_amount IS NULL AND to_currency IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_scheduled_to_amount_pair", "scheduled_txns", type_="check")
    op.drop_constraint("ck_scheduled_transfer_shape", "scheduled_txns", type_="check")
    op.drop_constraint("fk_scheduled_txns_to_account_id", "scheduled_txns", type_="foreignkey")
    op.drop_column("scheduled_txns", "last_error")
    op.drop_column("scheduled_txns", "to_currency")
    op.drop_column("scheduled_txns", "to_amount")
    op.drop_column("scheduled_txns", "to_account_id")
