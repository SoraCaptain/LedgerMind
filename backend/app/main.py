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
    logger.info("ledgermind_ready")
    yield
    logger.info("ledgermind_shutdown")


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
    """Insert default user and accounts if the table is empty.
    Categories are now per-user — seeded on first ledger creation instead.
    Skipped on SQLite (test environment) to avoid fixture name conflicts.
    """
    if settings.DATABASE_URL.startswith("sqlite"):
        return
    from app.database import SessionLocal
    from app.models.account import Account, AccountType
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
            db.flush()
            logger.info("default_user_seeded", user_id=default_user.id)

        if db.query(Account).count() == 0:
            defaults = [
                Account(name="支付宝", type=AccountType.alipay, default_currency="HKD"),
                Account(name="微信", type=AccountType.wechat, default_currency="HKD"),
                Account(name="现金", type=AccountType.cash, default_currency="HKD"),
            ]
            db.add_all(defaults)
            logger.info("default_accounts_seeded", count=len(defaults))

        db.commit()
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

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Tighten in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Routers ──────────────────────────────────────────────────────────────────
from app.routers import accounts, categories, transactions, reports, signal_webhook, users, ledgers, budgets  # noqa: E402
from app.routers.currencies import router as currencies_router  # noqa: E402
from app.routers.agent import router as agent_router  # noqa: E402
from app.routers.upload import router as upload_router  # noqa: E402

app.include_router(accounts.router, prefix="/api/v1")
app.include_router(categories.router, prefix="/api/v1")
app.include_router(transactions.router, prefix="/api/v1")
app.include_router(reports.router, prefix="/api/v1")
app.include_router(signal_webhook.router, prefix="/api/v1")
app.include_router(currencies_router, prefix="/api/v1")
app.include_router(users.router, prefix="/api/v1")
app.include_router(ledgers.router, prefix="/api/v1")
app.include_router(budgets.router, prefix="/api/v1")
app.include_router(agent_router, prefix="/api/v1")
app.include_router(upload_router, prefix="/api/v1")


# ── Health check ─────────────────────────────────────────────────────────────
@app.get("/health", tags=["health"])
def health():
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}
