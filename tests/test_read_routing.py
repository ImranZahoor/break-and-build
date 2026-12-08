"""Read/write routing: reads bind to the replica engine when configured,
writes always bind to the primary engine.

No second real database is needed to prove the routing itself: these tests
build engines from `Settings` directly (same pattern as test_db_pool.py) and
inspect which engine a session binds to. `replica_database_url` is pointed
at the same test database as `database_url` -- a distinct engine object is
still a distinct bind, which is all that matters for "does a read session
use the read engine, not the write engine".
"""

from sqlalchemy.ext.asyncio import async_sessionmaker

from echo.config import get_settings
from echo.db import build_engine, build_read_engine, engine, read_engine

settings = get_settings()


async def test_reads_use_replica_engine_when_configured():
    custom = settings.model_copy(update={"replica_database_url": settings.database_url})
    write_engine = build_engine(custom)
    try:
        read_eng = build_read_engine(custom, write_engine)
        try:
            assert read_eng is not write_engine

            session_factory = async_sessionmaker(read_eng, expire_on_commit=False)
            async with session_factory() as session:
                # AsyncSession.get_bind() returns the underlying sync
                # Engine an AsyncEngine wraps, not the AsyncEngine itself.
                assert session.get_bind() is read_eng.sync_engine
                assert session.get_bind() is not write_engine.sync_engine
        finally:
            await read_eng.dispose()
    finally:
        await write_engine.dispose()


async def test_writes_always_use_primary_engine():
    # Even with a replica configured, a write session binds to the primary
    # engine -- build_engine() never looks at replica_database_url at all.
    custom = settings.model_copy(update={"replica_database_url": settings.database_url})
    write_engine = build_engine(custom)
    try:
        read_eng = build_read_engine(custom, write_engine)
        try:
            session_factory = async_sessionmaker(write_engine, expire_on_commit=False)
            async with session_factory() as session:
                assert session.get_bind() is write_engine.sync_engine
                assert session.get_bind() is not read_eng.sync_engine
        finally:
            await read_eng.dispose()
    finally:
        await write_engine.dispose()


async def test_default_without_replica_uses_primary_for_reads():
    custom = settings.model_copy(update={"replica_database_url": None})
    write_engine = build_engine(custom)
    try:
        read_eng = build_read_engine(custom, write_engine)
        # No replica configured: the read engine *is* the primary engine,
        # not merely one pointed at the same URL.
        assert read_eng is write_engine
    finally:
        await write_engine.dispose()


def test_module_level_read_engine_defaults_to_primary():
    # The real app wiring: with no REPLICA_DATABASE_URL in the environment,
    # echo.db's module-level read_engine is the same object as the write
    # engine, so get_read_session() behaves exactly like get_session().
    assert read_engine is engine
