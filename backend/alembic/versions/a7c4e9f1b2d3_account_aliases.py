"""account user-managed aliases

Revision ID: a7c4e9f1b2d3
Revises: f3b8c2d94e01
Create Date: 2026-09-26

Adds ``accounts.aliases`` (JSON list of alternative names, matched
case-insensitively by _resolve_account as the LAST tier) and backfills the
bilingual aliases of the seeded default accounts, replacing the hardcoded
alipay→支付宝 … map removed from resolvers.py in the same change.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "a7c4e9f1b2d3"
down_revision = "f3b8c2d94e01"
branch_labels = None
depends_on = None

# Seeded default accounts and the bilingual aliases they now carry
# (see create_ledger_node — kept in sync there).
_SEED_ALIASES = [
    ("支付宝", '["alipay"]'),
    ("微信", '["wechat"]'),
    ("现金", '["cash"]'),
]


def upgrade() -> None:
    op.add_column("accounts", sa.Column("aliases", sa.JSON(), nullable=True))
    # don't clobber user-managed aliases (column just added, but be safe)
    for name, aliases_json in _SEED_ALIASES:
        op.execute(
            sa.text(
                "UPDATE accounts SET aliases = CAST(:aliases AS json) "
                "WHERE name = :name AND aliases IS NULL"
            ).bindparams(aliases=aliases_json, name=name)
        )


def downgrade() -> None:
    op.drop_column("accounts", "aliases")
