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


def test_category_user_id_not_nullable(integration_engine):
    """Migration a3f7c21d94e8 tightened categories to per-user (user_id NOT NULL)."""
    cols = {c["name"]: c for c in inspect(integration_engine).get_columns("categories")}
    assert cols["user_id"]["nullable"] is False
