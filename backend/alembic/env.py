import os
import sys
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

# Make app importable from the backend directory
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.core.config import settings  # noqa: E402
from app.database import Base  # noqa: E402

# Import all models so Alembic can detect them for autogenerate
import app.models.user  # noqa: F401, E402
import app.models.ledger  # noqa: F401, E402
import app.models.account  # noqa: F401, E402
import app.models.balance_adjustment  # noqa: F401, E402
import app.models.category  # noqa: F401, E402
import app.models.transaction  # noqa: F401, E402
import app.models.budget  # noqa: F401, E402
import app.models.txn_attachment  # noqa: F401, E402
import app.models.scheduled_txn  # noqa: F401, E402
import app.models.chat_message  # noqa: F401, E402
import app.models.user_profile  # noqa: F401, E402

# this is the Alembic Config object
config = context.config

# Override sqlalchemy.url with the value from Settings (honours .env)
config.set_main_option("sqlalchemy.url", settings.DATABASE_URL)

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
