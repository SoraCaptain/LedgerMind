"""Integration test fixtures — real PostgreSQL (dedicated ledgermind_test DB),
schema applied via real Alembic migrations, optionally a real vLLM endpoint.

These tests live OUTSIDE tests/ (not in testpaths) so the default
``uv run pytest`` keeps running only the SQLite unit tests.

Run (from backend/):

    RUN_INTEGRATION=1 uv run pytest tests_integration -v           # REST + agent(mock LLM) + webhook
    RUN_INTEGRATION=1 uv run pytest tests_integration -m llm -v    # additionally needs live vLLM

Do NOT mix with unit tests in one pytest invocation — tests/conftest.py
patches DATABASE_URL to SQLite at collection time and would conflict.

Environment knobs:
    INTEGRATION_DATABASE_URL  (default postgresql://ledger:ledger@localhost:5432/ledgermind_test)
    INTEGRATION_ADMIN_DB      maintenance DB used to CREATE/DROP the test DB (default "postgres")
    INTEGRATION_KEEP_DB=1     keep the test database after the session (debugging)
"""

import json
import os
import shutil
import tempfile

import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

if not os.environ.get("RUN_INTEGRATION"):

    @pytest.fixture(scope="session", autouse=True)
    def _integration_gate():
        pytest.skip("integration tests are gated: set RUN_INTEGRATION=1")

else:
    # ── Environment must be prepared before ANY app import ────────────────────
    INTEGRATION_DB_URL = os.environ.get(
        "INTEGRATION_DATABASE_URL",
        "postgresql://ledger:ledger@localhost:5432/ledgermind_test",
    )
    os.environ["DATABASE_URL"] = INTEGRATION_DB_URL
    os.environ["SIGNAL_PHONE_NUMBER"] = ""  # _send_signal_reply becomes a no-op log
    os.environ.setdefault("LLM_DISABLE_THINKING", "1")  # fast classifier turns
    # webhook router is disabled by default now; the integration suite
    # covers it, so opt in for the test app instance
    os.environ.setdefault("ENABLE_SIGNAL_WEBHOOK", "1")
    _MEM_DIR = tempfile.mkdtemp(prefix="ledgermind_it_mem_")
    os.environ.setdefault("MEMORY_DB_PATH", os.path.join(_MEM_DIR, "memory.sqlite3"))

    from sqlalchemy import create_engine, inspect, text  # noqa: E402
    from sqlalchemy.engine.url import make_url  # noqa: E402
    from sqlalchemy.orm import sessionmaker  # noqa: E402

    _db_url = make_url(INTEGRATION_DB_URL)
    TEST_DB_NAME = _db_url.database
    _admin_url = _db_url.set(database=os.environ.get("INTEGRATION_ADMIN_DB", "postgres"))

    def _drop_test_db() -> None:
        admin = create_engine(_admin_url, isolation_level="AUTOCOMMIT")
        with admin.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                    " WHERE datname = :d AND pid <> pg_backend_pid()"
                ),
                {"d": TEST_DB_NAME},
            )
            conn.execute(text(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}"'))
        admin.dispose()

    # ── Session: create DB, apply Alembic migrations, patch app.database ──────

    @pytest.fixture(scope="session")
    def integration_engine():
        try:
            admin = create_engine(_admin_url, isolation_level="AUTOCOMMIT")
            with admin.connect() as conn:
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                        " WHERE datname = :d AND pid <> pg_backend_pid()"
                    ),
                    {"d": TEST_DB_NAME},
                )
                conn.execute(text(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}"'))
                conn.execute(text(f'CREATE DATABASE "{TEST_DB_NAME}"'))
            admin.dispose()
        except Exception as exc:
            pytest.skip(
                f"PostgreSQL unreachable ({exc}). Start it with: docker compose up -d postgres"
            )

        # Schema comes from the real migration history (not metadata.create_all)
        from alembic import command
        from alembic.config import Config as AlembicConfig

        cfg = AlembicConfig(os.path.join(BACKEND_DIR, "alembic.ini"))
        cfg.set_main_option("script_location", os.path.join(BACKEND_DIR, "alembic"))
        cfg.set_main_option("sqlalchemy.url", INTEGRATION_DB_URL)
        command.upgrade(cfg, "head")

        engine = create_engine(INTEGRATION_DB_URL, pool_pre_ping=True)

        # Same patching trick as tests/conftest.py, but pointing at real PG.
        # (DATABASE_URL env var already steered the initial engine here; this
        # guarantees a single shared engine + SessionLocal for the session.)
        import app.database as _db_module

        _db_module.engine = engine
        _db_module.SessionLocal = sessionmaker(
            autocommit=False, autoflush=False, bind=engine
        )

        yield engine

        engine.dispose()
        if not os.environ.get("INTEGRATION_KEEP_DB"):
            try:
                _drop_test_db()
            except Exception:
                pass
        shutil.rmtree(_MEM_DIR, ignore_errors=True)

    # ── Per-test: reset runtime singletons, then TRUNCATE everything ─────────

    @pytest.fixture(autouse=True)
    def _reset_between_tests(integration_engine):
        from app.agent.runtime import agent_runtime

        agent_runtime._pending.clear()
        agent_runtime.memory_managers.clear()
        agent_runtime.app = None  # force rebuild so classifier patches apply
        yield

        tables = [
            t for t in inspect(integration_engine).get_table_names()
            if t != "alembic_version"
        ]
        if tables:
            listed = ", ".join(f'"{t}"' for t in tables)
            with integration_engine.begin() as conn:
                conn.execute(text(f"TRUNCATE TABLE {listed} RESTART IDENTITY CASCADE"))

    # ── DB helpers ─────────────────────────────────────────────────────────────

    @pytest.fixture()
    def db(integration_engine):
        from app.database import SessionLocal

        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    @pytest.fixture()
    def seed_user(db, client):
        """Create user + active ledger + cash account; returns (user, ledger).

        Also switches the REST client's token to the new user (identity is
        token-based now; ?user_id= params in tests are ignored no-ops). Use
        ``client.impersonate(uid)`` to act as a different user afterwards."""

        def _seed(phone: str, *, name: str = "ITUser", currency: str = "HKD",
                  accounts: tuple[str, ...] = ("现金",)):
            from app.models.account import Account, AccountType
            from app.models.ledger import Ledger
            from app.models.user import User

            user = User(phone=phone, name=name, base_currency=currency)
            db.add(user)
            db.flush()
            ledger = Ledger(owner_id=user.id, name=f"{name}Ledger", currency=currency)
            db.add(ledger)
            db.flush()
            user.last_ledger_id = ledger.id
            for acc_name in accounts:
                db.add(Account(user_id=user.id, name=acc_name, type=AccountType.cash,
                               default_currency=currency))
            db.commit()
            db.refresh(user)
            db.refresh(ledger)
            client.impersonate(user.id)
            return user, ledger

        return _seed

    # ── REST client (lifespan seeds currencies + default user after TRUNCATE) ─

    @pytest.fixture()
    def client(integration_engine):
        from fastapi.testclient import TestClient

        from app.core import security
        from app.main import app as fastapi_app

        with TestClient(fastapi_app) as c:
            # lifespan seeds the passwordless default user (id 1 after TRUNCATE
            # RESTART IDENTITY) — authenticate as it by default; seed_user/
            # impersonate switch identities per test.
            c.impersonate = lambda uid: c.headers.__setitem__(
                "Authorization", f"Bearer {security.create_token(uid)}"
            )
            c.impersonate(1)
            yield c

    # ── Fake LLM for the classifier node ──────────────────────────────────────

    class _FakeLLM:
        """Minimal stand-in for the ChatOpenAI client — canned classifier JSON."""

        def __init__(self, payload: str):
            self.payload = payload

        async def ainvoke(self, messages):
            resp = type("Resp", (), {"content": self.payload})()
            return resp

    @pytest.fixture()
    def fake_llm(monkeypatch):
        """set_payload(dict|str) swaps the classifier's LLM. Apply BEFORE agent_rt
        if you care about build-time binding (invoke-time is always patched)."""
        import app.agent.graphs.classifier as classifier

        def set_payload(payload):
            if isinstance(payload, dict):
                payload = json.dumps(payload, ensure_ascii=False)
            monkeypatch.setattr(
                classifier, "get_text_llm", lambda temperature=0.0: _FakeLLM(payload)
            )

        return set_payload

    @pytest.fixture()
    async def agent_rt(integration_engine):
        """agent_runtime with the graph rebuilt (picks up any classifier patch)."""
        from app.agent.runtime import agent_runtime

        agent_runtime.app = None
        await agent_runtime.initialize()
        return agent_runtime

    # ── Real-LLM reachability probe (layer C) ─────────────────────────────────

    @pytest.fixture(scope="session")
    def llm_base_url(integration_engine):
        import httpx

        from app.agent.config import settings as agent_settings

        url = agent_settings.llm_api_url
        try:
            r = httpx.get(f"{url}/models", timeout=5)
            r.raise_for_status()
        except Exception as exc:
            pytest.skip(f"LLM endpoint {url} unreachable ({exc})")
        return url
