"""Connection pool is tunable via Settings; stage-01 defaults are preserved."""

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import create_async_engine

from echo.config import Settings, get_settings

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
    try:
        assert engine.pool.size() == 3
        assert engine.pool._max_overflow == 7
        assert engine.pool._timeout == 15
    finally:
        pass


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
