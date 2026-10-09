"""category user-managed aliases

Revision ID: b9e2f4a6c8d1
Revises: f7a2c9d4e3b1
Create Date: 2026-10-09

Adds ``categories.aliases`` (JSON list of alternative names), mirroring
``accounts.aliases``: the ledger-import flow (LEDGER_IMPORT_DESIGN.md §6)
persists confirmed source-category mappings here — e.g. a 团团 export's
蔬菜/水果 mapped onto the user's 餐饮 — so re-imports resolve without
asking again. Literal-name matches always win; an alias never hijacks a
real category name. No backfill: user mappings start empty.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "b9e2f4a6c8d1"
down_revision = "f7a2c9d4e3b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("categories", sa.Column("aliases", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("categories", "aliases")
