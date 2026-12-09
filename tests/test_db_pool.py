"""Connection pool is tunable via Settings; stage-01 defaults are preserved."""

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import create_async_engine

from echo.config import Settings, get_settings
from echo.db import build_engine

settings = get_settings()


def test_engine_uses_pool_settings():
    custom = settings.model_copy(
        update={"db_pool_size": 3, "db_max_overflow": 7, "db_pool_timeout": 15}
    )
    engine = create_async_engine(
        custom.database_url,
        pool_size=custom.db_pool_size,
        max_overflow=custom.db_max_overflow,
        pool_timeout=custom.db_pool_timeout,
    )
    assert engine.pool.size() == 3
    assert engine.pool._max_overflow == 7
    assert engine.pool._timeout == 15


async def test_build_engine_wires_pool_settings():
    """Guards against build_engine silently dropping pool kwargs.

    Unlike test_engine_uses_pool_settings (which builds its own engine from
    scratch and only proves SQLAlchemy honors its own kwargs), this calls the
    real db.build_engine() -- the same function echo.db uses for the
    module-level engine -- and checks it threads Settings into
    create_async_engine().

    Non-default pool values (17/23/41) are used on purpose: SQLAlchemy's own
    built-in pool defaults happen to be 5/10/30, the same numbers Settings
    uses as its stage-01-compatible defaults (see test_defaults_match_stage01).
    So if build_engine's pool_size=/max_overflow=/pool_timeout= kwargs were
    deleted, the engine would fall back to 5/10/30 and this assertion against
    17/23/41 would fail -- whereas comparing against *default* settings would
    pass even with the wiring removed. No env vars, no module reload, no global
    pollution: build_engine takes the Settings explicitly.
    """
    custom = settings.model_copy(
        update={"db_pool_size": 17, "db_max_overflow": 23, "db_pool_timeout": 41}
    )
    engine = build_engine(custom)
    try:
        assert engine.pool.size() == custom.db_pool_size
        # No public accessor for these on the pool; private-attr access is
        # intentional and matches the pattern already used above.
        assert engine.pool._max_overflow == custom.db_max_overflow
        assert engine.pool._timeout == custom.db_pool_timeout
    finally:
        await engine.dispose()


def test_defaults_match_stage01():
    assert settings.db_pool_size == 5
    assert settings.db_max_overflow == 10
    assert settings.db_pool_timeout == 30


def test_invalid_pool_size_rejected():
    with pytest.raises(ValidationError):
        Settings(database_url=settings.database_url, db_pool_size=0)


def test_invalid_max_overflow_rejected():
    with pytest.raises(ValidationError):
        Settings(database_url=settings.database_url, db_max_overflow=-1)


def test_invalid_pool_timeout_rejected():
    with pytest.raises(ValidationError):
        Settings(database_url=settings.database_url, db_pool_timeout=0)


def test_invalid_statement_timeout_ms_rejected():
    with pytest.raises(ValidationError):
        Settings(database_url=settings.database_url, db_statement_timeout_ms=-1)
