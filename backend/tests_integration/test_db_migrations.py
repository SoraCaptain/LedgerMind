"""Layer B — Alembic migrations on real PostgreSQL.

The session fixture (conftest.integration_engine) already creates a fresh
database and upgrades it to head; these tests assert the resulting schema.
"""

import os

import pytest
from sqlalchemy import inspect, text

import app.main  # noqa: F401 — imports every model so Base.metadata is complete
from app.database import Base
from conftest import BACKEND_DIR

pytestmark = pytest.mark.integration

# Hand-maintained table sets rot (txn_attachments and user_profiles both
# lagged here); compare migrations against the models' own metadata instead.
MODEL_TABLES = frozenset(Base.metadata.tables)


def test_migrations_reach_head(integration_engine):
    """alembic_version is stamped at the current head revision."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(os.path.join(BACKEND_DIR, "alembic"))
    head = script.get_current_head()

    with integration_engine.connect() as conn:
        rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()

    assert rev == head


def test_all_model_tables_exist(integration_engine):
    tables = set(inspect(integration_engine).get_table_names())
    assert MODEL_TABLES == tables - {"alembic_version"}, (
        f"migration/model drift: models-only={sorted(MODEL_TABLES - tables)}, "
        f"migrations-only={sorted(tables - MODEL_TABLES - {'alembic_version'})}"
    )


def test_transaction_critical_columns(integration_engine):
    """Guards columns that late migrations added (txn_date, JSONB item_lines,
    cross-currency markers) — catches metadata/migration drift early."""
    cols = {c["name"] for c in inspect(integration_engine).get_columns("transactions")}
    required = {
        "txn_date", "item_lines",
        "foreign_currency", "foreign_currency_rate",
        "exchange_rate", "base_amount", "base_currency",
        "ledger_id", "user_id",
        "to_amount", "to_currency",
    }
    assert required <= cols


def test_default_currencies_seeded(integration_engine):
    """The data migration seeds the maintained currency list — the txn edit
    dialog's dual-currency dropdown reads it, and pre-TWD deployments miss
    the option otherwise. Re-runs the migration (the per-test TRUNCATE wipes
    whatever the session's initial upgrade seeded)."""
    from alembic import command
    from alembic.config import Config as AlembicConfig

    cfg = AlembicConfig(os.path.join(BACKEND_DIR, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(BACKEND_DIR, "alembic"))
    try:
        # anchor below the seed migration by revision id — a "-1" offset
        # rots as new migrations land on top of head
        command.downgrade(cfg, "b41f017eaa20")
        # pre-migration state plus user edits: a renamed default row and a
        # deleted one — ON CONFLICT must keep the former, resurrect the latter.
        # Clear first: in isolation no sibling teardown has truncated yet.
        with integration_engine.begin() as conn:
            conn.execute(text("DELETE FROM currencies"))
            conn.execute(
                text("INSERT INTO currencies (code, name, created_at) VALUES "
                     "('HKD', '港紙', now() AT TIME ZONE 'UTC'), "
                     "('CNY', '人民币', now() AT TIME ZONE 'UTC'), "
                     "('USD', '美元', now() AT TIME ZONE 'UTC')")
            )
        command.upgrade(cfg, "head")
    finally:
        command.upgrade(cfg, "head")

    with integration_engine.connect() as conn:
        rows = dict(conn.execute(text("SELECT code, name FROM currencies")).fetchall())
    assert {"HKD", "CNY", "JPY", "USD", "TWD"} <= set(rows)
    assert rows["HKD"] == "港紙"


def test_category_user_id_not_nullable(integration_engine):
    """Migration a3f7c21d94e8 tightened categories to per-user (user_id NOT NULL)."""
    cols = {c["name"]: c for c in inspect(integration_engine).get_columns("categories")}
    assert cols["user_id"]["nullable"] is False
