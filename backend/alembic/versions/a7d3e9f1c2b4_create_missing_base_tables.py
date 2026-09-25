"""create missing base tables (currencies, budgets, budget_alerts)

Revision ID: a7d3e9f1c2b4
Revises: e4a2c1f07b31
Create Date: 2026-02-14

These tables were only ever created by Base.metadata.create_all() at app
startup — no migration created them, so a fresh database running
`alembic upgrade head` ended up without them. This revision is a no-op on
existing databases (CREATE ... IF NOT EXISTS).
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'a7d3e9f1c2b4'
down_revision: Union[str, None] = 'e4a2c1f07b31'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS currencies (
            id serial NOT NULL PRIMARY KEY,
            code varchar(3) NOT NULL,
            name varchar(100) NOT NULL,
            created_at timestamp without time zone NOT NULL
        )
        """
    )
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_currencies_code ON currencies (code)")

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS budgets (
            id serial NOT NULL PRIMARY KEY,
            user_id integer NOT NULL REFERENCES users(id),
            ledger_id integer NOT NULL REFERENCES ledgers(id),
            period varchar(6) NOT NULL,
            total_limit numeric(18,4),
            per_category_limits json,
            created_at timestamp without time zone NOT NULL DEFAULT now(),
            updated_at timestamp without time zone NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_budgets_user_id ON budgets (user_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_budgets_ledger_id ON budgets (ledger_id)")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_budget_user_ledger_period"
        " ON budgets (user_id, ledger_id, period)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS budget_alerts (
            id serial NOT NULL PRIMARY KEY,
            user_id integer NOT NULL REFERENCES users(id),
            ledger_id integer NOT NULL REFERENCES ledgers(id),
            period varchar(6) NOT NULL,
            category varchar(100),
            used_amount numeric(18,4) NOT NULL,
            limit_amount numeric(18,4) NOT NULL,
            alerted_at timestamp without time zone NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_budget_alerts_user_id ON budget_alerts (user_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_budget_alerts_ledger_id ON budget_alerts (ledger_id)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS budget_alerts")
    op.execute("DROP TABLE IF EXISTS budgets")
    op.execute("DROP TABLE IF EXISTS currencies")
