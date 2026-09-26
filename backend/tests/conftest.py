"""
Shared test fixtures.

Patches app.database to use an in-memory SQLite database *before* any app
module creates a PostgreSQL engine, so tests run without a real PostgreSQL.
"""

import os

# ── Must be set before any app imports ────────────────────────────────────────
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Patch the module-level engine in app.database so lifespan uses SQLite too
import app.database as _db_module  # noqa: E402

_test_engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,  # all connections share the same in-memory DB
)
_TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_test_engine)

_db_module.engine = _test_engine
_db_module.SessionLocal = _TestingSessionLocal

from app.database import Base, get_db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def create_tables():
    """Create all tables and seed test user+ledger once for the entire test session."""
    import app.models.user  # noqa: F401
    import app.models.ledger  # noqa: F401
    import app.models.account  # noqa: F401
    import app.models.balance_adjustment  # noqa: F401
    import app.models.category  # noqa: F401
    import app.models.transaction  # noqa: F401
    import app.models.txn_attachment  # noqa: F401
    import app.models.budget  # noqa: F401
    import app.models.chat_message  # noqa: F401

    Base.metadata.create_all(bind=_test_engine)

    # Seed test user + ledger (transaction tests require ledger_id=1)
    from app.models.user import User
    from app.models.ledger import Ledger
    seed_session = _TestingSessionLocal()
    try:
        test_user = User(phone="+00000000000", name="TestUser", base_currency="CNY")
        seed_session.add(test_user)
        seed_session.flush()
        test_ledger = Ledger(owner_id=test_user.id, name="TestLedger", currency="CNY")
        seed_session.add(test_ledger)
        seed_session.flush()
        # active ledger — balance adjustments resolve it for their txn
        test_user.last_ledger_id = test_ledger.id
        seed_session.commit()
    finally:
        seed_session.close()

    yield
    Base.metadata.drop_all(bind=_test_engine)


@pytest.fixture()
def db():
    """Provide a transactional DB session rolled back after each test."""
    connection = _test_engine.connect()
    transaction = connection.begin()
    session = _TestingSessionLocal(bind=connection)

    yield session

    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture()
def client(db):
    """FastAPI TestClient with the DB dependency overridden.
    Test user + ledger are seeded at session scope in create_tables."""

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
