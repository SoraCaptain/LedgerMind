"""off-book accounts

Revision ID: d4b7c2e8f1a5
Revises: c2d8f4a6e9b1
Create Date: 2026-09-28

Adds ``accounts.off_book`` — accounts whose funds are not the user's
(公司卡/代付…). Txns paying FROM an off-book account are excluded from
income/expense stats and asset totals by default; the account keeps its own
running balance. Toggleable per account via REST / agent.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "d4b7c2e8f1a5"
down_revision = "c2d8f4a6e9b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("accounts", sa.Column("off_book", sa.Boolean(), nullable=False, server_default=sa.text("false")))


def downgrade() -> None:
    op.drop_column("accounts", "off_book")
