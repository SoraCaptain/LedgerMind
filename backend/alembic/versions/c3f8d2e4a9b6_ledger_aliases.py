"""ledger user-managed aliases

Revision ID: c3f8d2e4a9b6
Revises: b9e2f4a6c8d1
Create Date: 2026-10-09

Adds ``ledgers.aliases`` (JSON list of alternative names), mirroring
``accounts.aliases``/``categories.aliases``: the ledger-import flow
(LEDGER_IMPORT_DESIGN.md) maps the source app's own ledger column (团团's
「202512 关东」 etc.) onto the user's ledgers — confirmed mappings persist
here so re-imports resolve without asking. No backfill.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "c3f8d2e4a9b6"
down_revision = "b9e2f4a6c8d1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ledgers", sa.Column("aliases", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("ledgers", "aliases")
