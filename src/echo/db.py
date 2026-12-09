"""Async SQLAlchemy engine/session plumbing.

`Base` is the declarative base later models (Task 2+) register against.
`get_session` is the FastAPI dependency write routes use to get an
`AsyncSession` bound to the primary.

`get_read_session` is the counterpart for read-only routes: bound to a
replica engine when `Settings.replica_database_url` is set, otherwise it
falls back to the same primary engine `get_session` uses, so single-database
behavior (and every pre-replica test) is unchanged by default.
"""

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from echo.config import Settings, get_settings


class Base(DeclarativeBase):
    pass


def _connect_args(settings: Settings) -> dict:
    """asyncpg connect_args applying Settings.db_statement_timeout_ms.

    0 (the default) means no timeout -- no connect_args at all, so engines
    built with the default settings are byte-for-byte what they were before
    this existed. Non-zero sets Postgres's per-connection statement_timeout
    (asyncpg server_settings takes it as a string, in milliseconds).
    """
    if settings.db_statement_timeout_ms == 0:
        return {}
    return {
        "server_settings": {
            "statement_timeout": str(settings.db_statement_timeout_ms)
        }
    }


def build_engine(settings: Settings) -> AsyncEngine:
    """Construct the async engine, threading pool settings from `settings`."""
    return create_async_engine(
        settings.database_url,
        future=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout,
        connect_args=_connect_args(settings),
    )


def build_read_engine(settings: Settings, primary_engine: AsyncEngine) -> AsyncEngine:
    """Construct the read engine.

    No `replica_database_url` configured -> return the primary engine
    itself (same object, not merely the same URL), so reads fall back to
    the primary with no separate pool. Configured -> a distinct engine
    against the replica, with the same pool settings as the primary.
    """
    if settings.replica_database_url is None:
        return primary_engine
    return create_async_engine(
        settings.replica_database_url,
        future=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout,
        connect_args=_connect_args(settings),
    )


settings = get_settings()

engine = build_engine(settings)
read_engine = build_read_engine(settings, engine)

async_session_factory = async_sessionmaker(engine, expire_on_commit=False)
read_session_factory = async_sessionmaker(read_engine, expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    """Write dependency: always the primary. Never use this engine's result
    for reads you want served by a replica -- use `get_read_session`."""
    async with async_session_factory() as session:
        yield session


async def get_read_session() -> AsyncIterator[AsyncSession]:
    """Read dependency: the replica when configured, else the primary."""
    async with read_session_factory() as session:
        yield session
