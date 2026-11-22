import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from typing import AsyncGenerator

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.core.logging import configure_logging

# Configure structured logging before anything else
configure_logging()
logger = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator:
    logger.info("ledgermind_starting", base_currency=settings.BASE_CURRENCY)
    _create_tables()
    _seed_currencies()
    _seed_defaults()
    # Initialize agent runtime (graph + tools)
    try:
        from app.agent.runtime import agent_runtime
        await agent_runtime.initialize()
        logger.info("agent_runtime_initialized")
    except Exception as exc:
        logger.warning("agent_runtime_init_failed", error=str(exc))
    _start_scheduled_loop()
    logger.info("ledgermind_ready")
    yield
    # Flush pending Langfuse spans and reap the client's background threads
    # (shutdown joins exporter queues — off the event loop)
    from app.agent.observability import shutdown_tracing

    await asyncio.to_thread(shutdown_tracing)
    _stop_scheduled_loop()
    logger.info("ledgermind_shutdown")


# Background loop firing due scheduled-txn rules. The module-level task
# reference is REQUIRED — asyncio keeps only weak refs to tasks, an
# unreferenced one can be garbage-collected mid-flight.
_scheduled_task: asyncio.Task | None = None
_SCHEDULED_TICK_SEC = 60


def _start_scheduled_loop() -> None:
    """Single-instance scheduler: one backend replica (docker-compose), no
    row locking. Skipped on SQLite (tests) — the service functions are
    exercised directly there."""
    global _scheduled_task
    if settings.DATABASE_URL.startswith("sqlite"):
        return

    async def _loop() -> None:
        from app.services.scheduled_txn import run_due_schedules
        while True:
            try:
                await asyncio.to_thread(run_due_schedules)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("scheduled_tick_failed", error=str(exc))
            await asyncio.sleep(_SCHEDULED_TICK_SEC)

    _scheduled_task = asyncio.create_task(_loop())
    logger.info("scheduled_loop_started", tick_sec=_SCHEDULED_TICK_SEC)


def _stop_scheduled_loop() -> None:
    global _scheduled_task
    if _scheduled_task is not None:
        _scheduled_task.cancel()
        _scheduled_task = None


def _create_tables() -> None:
    """Create all database tables (idempotent – skips existing tables)."""
    from app.database import Base, engine
    # Import all models so SQLAlchemy registers them with Base.metadata
    import app.models.user  # noqa: F401
    import app.models.ledger  # noqa: F401
    import app.models.account  # noqa: F401
    import app.models.balance_adjustment  # noqa: F401
    import app.models.category  # noqa: F401
    import app.models.currency  # noqa: F401
    import app.models.transaction  # noqa: F401
    import app.models.budget  # noqa: F401
    import app.models.scheduled_txn  # noqa: F401
    import app.models.chat_message  # noqa: F401
    import app.models.user_profile  # noqa: F401

    Base.metadata.create_all(bind=engine)
    logger.info("db_tables_created_or_verified")


def _seed_currencies() -> None:
    """Insert default currency list (HKD first) if the table is empty."""
    if settings.DATABASE_URL.startswith("sqlite"):
        return
    from app.database import SessionLocal
    from app.models.currency import Currency

    db = SessionLocal()
    try:
        if db.query(Currency).count() == 0:
            defaults = [
                Currency(code="HKD", name="港元"),
                Currency(code="CNY", name="人民币"),
                Currency(code="JPY", name="日元"),
                Currency(code="USD", name="美元"),
                Currency(code="TWD", name="新台币"),
                Currency(code="AUD", name="澳元"),
            ]
            db.add_all(defaults)
            db.commit()
            logger.info("default_currencies_seeded", count=len(defaults))
    except Exception as exc:
        logger.error("seed_currencies_failed", error=str(exc))
        db.rollback()
    finally:
        db.close()


def _seed_defaults() -> None:
    """Insert default user if the table is empty.
    Categories AND accounts are now seeded per-user on first ledger creation
    (see create_ledger_node). Skipped on SQLite (test environment) to avoid
    fixture name conflicts.
    """
    if settings.DATABASE_URL.startswith("sqlite"):
        return
    from app.database import SessionLocal
    from app.models.user import User

    db = SessionLocal()
    try:
        if db.query(User).count() == 0:
            default_user = User(
                phone="+0000000000",
                name="默认用户",
                base_currency=settings.BASE_CURRENCY,
            )
            db.add(default_user)
            db.commit()
            logger.info("default_user_seeded", user_id=default_user.id)
    except Exception as exc:
        logger.error("seed_failed", error=str(exc))
        db.rollback()
    finally:
        db.close()


app = FastAPI(
    title="LedgerMind",
    description="Vibe-Led Multi-Currency Finance System – Jetson Edition",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS: only when extra origins are explicitly configured. Both the vite dev
# server (proxies /api) and the nginx/caddy deployments serve the frontend
# same-origin, so no CORS headers are needed by default. Auth is a Bearer
# header (not cookies), so allow_credentials stays off.
_origins = [o.strip() for o in settings.ALLOWED_ORIGINS.split(",") if o.strip()]
if _origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# ── Routers ──────────────────────────────────────────────────────────────────
from app.routers import accounts, categories, transactions, reports, users, ledgers, budgets  # noqa: E402
from app.routers import scheduled as scheduled_router  # noqa: E402
from app.routers import attachments as attachments_router  # noqa: E402
from app.routers.auth import router as auth_router  # noqa: E402
from app.routers.currencies import router as currencies_router  # noqa: E402
from app.routers.agent import router as agent_router  # noqa: E402
from app.routers.upload import router as upload_router  # noqa: E402

app.include_router(accounts.router, prefix="/api/v1")
app.include_router(categories.router, prefix="/api/v1")
app.include_router(transactions.router, prefix="/api/v1")
app.include_router(reports.router, prefix="/api/v1")
# Signal webhook: DISABLED by default (signal-cli is decommissioned for the
# public deployment — the endpoint trusts envelope.source and must only be
# reachable from an internal network). Set ENABLE_SIGNAL_WEBHOOK=1 only when
# signal-cli runs again on the internal docker network.
if settings.ENABLE_SIGNAL_WEBHOOK:
    from app.routers import signal_webhook  # noqa: E402

    app.include_router(signal_webhook.router, prefix="/api/v1")
    logger.info("signal_webhook_enabled")
app.include_router(currencies_router, prefix="/api/v1")
app.include_router(users.router, prefix="/api/v1")
app.include_router(auth_router, prefix="/api/v1")
app.include_router(ledgers.router, prefix="/api/v1")
app.include_router(budgets.router, prefix="/api/v1")
app.include_router(scheduled_router.router, prefix="/api/v1")
app.include_router(agent_router, prefix="/api/v1")
app.include_router(upload_router, prefix="/api/v1")
app.include_router(attachments_router.router, prefix="/api/v1")


# ── Health check ─────────────────────────────────────────────────────────────
@app.get("/health", tags=["health"])
def health():
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}
