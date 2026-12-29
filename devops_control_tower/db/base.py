"""Database configuration and base setup for DevOps Control Tower."""

import os
from typing import Generator, Optional

import sqlalchemy as sa
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine.url import URL, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import QueuePool


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""

    pass


# Default to a local SQLite database when DATABASE_URL is not provided.
DEFAULT_DATABASE_URL = "sqlite:///./devops_control_tower.db"


def _ensure_sync_driver(url: URL) -> URL:
    """Force a synchronous driver for Alembic and the ORM engine."""

    if url.drivername.startswith("postgresql+"):
        # Normalize any async driver variants to psycopg (sync)
        if any(token in url.drivername for token in ("async", "aiopg")):
            url = url.set(drivername="postgresql+psycopg")
    elif url.drivername.startswith("sqlite+"):
        # Align async SQLite drivers to the synchronous default
        if "aiosqlite" in url.drivername:
            url = url.set(drivername="sqlite")

    return url


def get_database_url(raw_url: Optional[str] = None) -> str:
    """Return a database URL with a guaranteed synchronous driver."""
    from ..config import get_settings

    settings_url = None
    try:
        settings_url = get_settings().database_url
    except Exception:
        pass

    url = make_url(
        raw_url or os.getenv("DATABASE_URL") or settings_url or DEFAULT_DATABASE_URL
    )
    # Use render_as_string with hide_password=False to preserve the actual password
    # str(url) would mask the password with *** which breaks authentication
    return _ensure_sync_driver(url).render_as_string(hide_password=False)


_engine: Optional[Engine] = None


def get_engine() -> Engine:
    """
    Create and cache the database engine.

    This is lazy-loaded to ensure environment variables are read at runtime,
    not at module import time (which would happen during Docker build).
    """
    global _engine
    if _engine is not None:
        return _engine

    database_url = get_database_url()

    if database_url.startswith("sqlite"):
        # StaticPool lets two requests commit one another's unfinished writes.
        # A memory database still needs one persistent connection. Make its
        # checkout exclusive and fail fast if it is busy, even on re-entry.
        url = make_url(database_url)
        memory = (
            url.database in (None, "", ":memory:", "file::memory:")
            or url.query.get("mode") == "memory"
        )
        options = dict(pool_size=1, max_overflow=0, pool_timeout=0) if memory else {}
        _engine = create_engine(
            database_url,
            connect_args={"check_same_thread": False},
            poolclass=QueuePool,
            **options,
        )
    else:
        # PostgreSQL configuration for production
        _engine = create_engine(
            database_url,
            pool_size=20,
            max_overflow=30,
            pool_pre_ping=True,
            pool_recycle=3600,
        )

    return _engine


# Backwards compatibility: expose engine as a property that calls get_engine()
# This ensures the engine is created lazily when first accessed
class _EngineProxy:
    """Proxy to lazily access the engine."""

    def __getattr__(self, name: str):
        return getattr(get_engine(), name)


engine = _EngineProxy()


def get_session_local() -> sessionmaker:
    """Get a sessionmaker bound to the current engine."""
    return sessionmaker(autocommit=False, autoflush=False, bind=get_engine())


def get_db() -> Generator[Session, None, None]:
    """Dependency to get database session."""
    session_local = get_session_local()
    db = session_local()
    try:
        yield db
    finally:
        db.close()


async def init_database() -> None:
    """Initialize the database session factory.

    Note: Table creation is now managed by Alembic migrations.
    Run `alembic upgrade head` to create/update database schema.

    This function imports models to register them with SQLAlchemy's ORM
    for relationship mapping, but does NOT create tables.
    """
    # Import all models to ensure they're registered with Base
    # This is needed for SQLAlchemy relationship resolution
    from . import cwom_models  # noqa: F401
    from . import models  # noqa: F401

    # Verify database connection works
    engine = get_engine()
    with engine.connect() as conn:
        conn.execute(sa.text("SELECT 1"))

    print(
        "Database connection verified. "
        "Run 'alembic upgrade head' to ensure schema is up to date."
    )


async def drop_database() -> None:
    """Drop all database tables. Use with caution!"""
    from . import models  # noqa: F401

    Base.metadata.drop_all(bind=get_engine())
    print("Database tables dropped!")


# For backwards compatibility - lazy SessionLocal
def __getattr__(name: str):
    if name == "SessionLocal":
        return get_session_local()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
