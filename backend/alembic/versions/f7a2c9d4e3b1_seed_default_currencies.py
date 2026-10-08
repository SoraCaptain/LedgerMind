"""seed default currencies incl. TWD

Backfills the maintained currency list with the default set — deployments
seeded before TWD existed never got it, and the txn edit dialog's currency
dropdown reads this table. Full set (not only TWD) because on a fresh
database migrations run before the app seed, which then sees a non-empty
table and skips. ON CONFLICT DO NOTHING keeps rows the user already has;
deleted defaults do come back on re-upgrade — accepted trade-off for the
maintained list staying self-healing across deployments.

Revision ID: f7a2c9d4e3b1
Revises: b41f017eaa20
Create Date: 2026-02-15
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'f7a2c9d4e3b1'
down_revision: Union[str, None] = 'b41f017eaa20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEFAULT_CURRENCIES = [
    ("HKD", "港元"),
    ("CNY", "人民币"),
    ("JPY", "日元"),
    ("USD", "美元"),
    ("TWD", "新台币"),
]


def upgrade() -> None:
    rows = ",\n".join(
        f"    ('{code}', '{name}', now() AT TIME ZONE 'UTC')" for code, name in DEFAULT_CURRENCIES
    )
    op.execute(
        f"""
        INSERT INTO currencies (code, name, created_at) VALUES
{rows}
        ON CONFLICT (code) DO NOTHING
        """
    )


def downgrade() -> None:
    # Only TWD: the other four predate this migration and may be in live use.
    op.execute("DELETE FROM currencies WHERE code = 'TWD'")
