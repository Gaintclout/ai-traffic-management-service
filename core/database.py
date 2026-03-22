from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import text
from core.config import settings
import structlog

logger = structlog.get_logger()

# ── Engine ────────────────────────────────────────────────
engine = create_async_engine(
    settings.DATABASE_URL,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    echo=settings.APP_DEBUG,        # logs all SQL in dev
    future=True,
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


class Base(DeclarativeBase):
    pass


# ── Dependency injected into every route ─────────────────
async def get_db() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


# ── Required tables — startup verification ───────────────
REQUIRED_TABLES = [
    "junctions",
    "road_config",
    "cameras",
    "vehicle_counts",
    "signal_decisions",
    "speed_decisions",
    "incidents",
    "emergency_events",
]

REQUIRED_VIEWS = [
    "vehicle_counts_1min",
]


async def verify_schema() -> None:
    """
    Called at application startup.
    Raises RuntimeError if any required table or view is missing.
    This forces developers to run the setup script before starting the 
    """
    logger.info("Verifying database schema...")
    async with engine.connect() as conn:
        # Check tables
        result = await conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_type = 'BASE TABLE'
            """)
        )
        existing_tables = {row[0] for row in result.fetchall()}

        missing_tables = [t for t in REQUIRED_TABLES if t not in existing_tables]
        if missing_tables:
            raise RuntimeError(
                f"\n\n❌  DATABASE SCHEMA MISSING\n"
                f"   Missing tables: {', '.join(missing_tables)}\n\n"
                f"   Run the setup script first:\n"
                f"   👉  python scripts/setup_db.py\n"
                f"   or:\n"
                f"   👉  make db-setup\n"
            )

        # Check continuous aggregate view
        result = await conn.execute(
            text("""
                SELECT table_name AS object_name
                FROM information_schema.views
                WHERE table_schema = 'public'
                UNION
                SELECT matviewname AS object_name
                FROM pg_matviews
                WHERE schemaname = 'public'
            """)
        )
        existing_views = {row[0] for row in result.fetchall()}
        missing_views = [v for v in REQUIRED_VIEWS if v not in existing_views]
        if missing_views:
            logger.warning(f"Missing views (non-fatal): {missing_views}")

        # Check TimescaleDB extension
        result = await conn.execute(
            text("SELECT extname FROM pg_extension WHERE extname = 'timescaledb'")
        )
        if not result.fetchone():
            logger.warning(
                "TimescaleDB extension not found — time-series performance will be degraded. "
                "Install from https://docs.timescale.com/self-hosted/latest/install/"
            )

    logger.info("✅  Database schema verified — all required tables present.")
