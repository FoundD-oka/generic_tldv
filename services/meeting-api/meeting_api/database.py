import os
import logging
from sqlalchemy.orm import sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy import create_engine
from sqlalchemy.sql import text

from .models import Base

logger = logging.getLogger("meeting_api.database")

# --- Database Configuration ---
DB_HOST = os.environ.get("DB_HOST")
DB_PORT = os.environ.get("DB_PORT")
DB_NAME = os.environ.get("DB_NAME")
DB_USER = os.environ.get("DB_USER")
DB_PASSWORD = os.environ.get("DB_PASSWORD")
DB_SSL_MODE = os.environ.get("DB_SSL_MODE", "prefer")

# --- Validation at startup ---
if not all([DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD]):
    missing_vars = [
        var_name
        for var_name, var_value in {
            "DB_HOST": DB_HOST,
            "DB_PORT": DB_PORT,
            "DB_NAME": DB_NAME,
            "DB_USER": DB_USER,
            "DB_PASSWORD": DB_PASSWORD,
        }.items()
        if not var_value
    ]
    raise ValueError(f"Missing required database environment variables: {', '.join(missing_vars)}")

DATABASE_URL = f"postgresql+asyncpg://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
ssl_params = f"?sslmode={DB_SSL_MODE}" if DB_SSL_MODE else ""
# SQLAlchemy 2.1 は `postgresql://` の既定ドライバーを psycopg (v3) に変えた。
# 入れているのは psycopg2 なので、ドライバー名を明示する。
DATABASE_URL_SYNC = f"postgresql+psycopg2://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}{ssl_params}"

import ssl

asyncpg_ssl = None
if DB_SSL_MODE and DB_SSL_MODE.lower() in ("require", "prefer"):
    ssl_context = ssl.create_default_context()
    ssl_context.check_hostname = False
    ssl_context.verify_mode = ssl.CERT_NONE
    asyncpg_ssl = ssl_context
elif DB_SSL_MODE and DB_SSL_MODE.lower() in ("verify-ca", "verify-full"):
    asyncpg_ssl = True
elif DB_SSL_MODE and DB_SSL_MODE.lower() == "disable":
    asyncpg_ssl = False

connect_args = {}
if asyncpg_ssl is not None:
    connect_args["ssl"] = asyncpg_ssl
connect_args["statement_cache_size"] = 0

engine = create_async_engine(
    DATABASE_URL,
    connect_args=connect_args,
    echo=os.environ.get("LOG_LEVEL", "INFO").upper() == "DEBUG",
    # Defaults bumped from 5/5/30 → 20/20/10: gives headroom against future
    # connection leaks and fails fast (10s) when the pool is exhausted.
    # Pair with Postgres-side `idle_in_transaction_session_timeout=60s` to
    # auto-kill orphaned transactions (see deploy/compose + deploy/helm).
    pool_size=int(os.environ.get("DB_POOL_SIZE", "20")),
    max_overflow=int(os.environ.get("DB_MAX_OVERFLOW", "20")),
    pool_timeout=int(os.environ.get("DB_POOL_TIMEOUT", "10")),
    pool_recycle=1800,
    pool_pre_ping=True,
    pool_reset_on_return="rollback",
)
async_session_local = sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)

sync_engine = create_engine(DATABASE_URL_SYNC)


async def get_db() -> AsyncSession:
    """FastAPI dependency to get an async database session."""
    async with async_session_local() as session:
        try:
            yield session
        finally:
            await session.close()


async def ensure_pg_trgm_extension():
    """Create pg_trgm before schema-sync so trigram indexes can be built.

    pg_trgm is a trusted extension since PG13, so the DB owner (the app user in
    every deployment) may create it. Fresh installs (compose/lite) never run the
    migration scripts, so without this the create_all of
    ix_transcription_text_trgm would fail. Best effort only: a failure here must
    not turn startup into a fail-fast (see #57).
    """
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    except Exception as e:
        logger.warning(f"Could not ensure pg_trgm extension (continuing): {e}")


async def init_db():
    """Converge database schema to match meeting-api models (idempotent)."""
    from schema_sync import ensure_schema
    from admin_models.models import Base as AdminBase
    logger.info(f"Initializing database tables at {DB_HOST}:{DB_PORT}/{DB_NAME}")
    await ensure_pg_trgm_extension()
    try:
        await ensure_schema(engine, Base, prerequisites=AdminBase)
        logger.info("Database tables checked/created successfully.")
    except Exception as e:
        logger.error(f"Error initializing database tables: {e}", exc_info=True)
        raise


async def recreate_db():
    """DANGEROUS: Drops all tables and recreates them."""
    if os.getenv("ALLOW_DROP_SCHEMA") != "true":
        raise RuntimeError("recreate_db disabled in production. Set ALLOW_DROP_SCHEMA=true to enable.")
    logger.warning(f"!!! DANGEROUS: Dropping and recreating all tables in {DB_NAME} at {DB_HOST}:{DB_PORT} !!!")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE;"))
            await conn.execute(text("CREATE SCHEMA public;"))
            await conn.run_sync(Base.metadata.create_all)
        logger.warning(f"!!! DANGEROUS OPERATION COMPLETE for {DB_NAME} at {DB_HOST}:{DB_PORT} !!!")
    except Exception as e:
        logger.error(f"Error recreating database tables: {e}", exc_info=True)
        raise
