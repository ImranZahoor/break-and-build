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
    assert engine.pool.size() == 3
    assert engine.pool._max_overflow == 7
    assert engine.pool._timeout == 15


def test_real_engine_wired_to_settings(monkeypatch):
    """Guards against the app engine silently dropping pool kwargs.

    Unlike test_engine_uses_pool_settings (which builds its own engine from
    scratch and only proves SQLAlchemy honors its own kwargs), this imports
    the actual module-level engine from echo.db and checks that db.py really
    threaded the application settings into create_async_engine().

    Note: SQLAlchemy's own built-in pool defaults happen to be pool_size=5,
    max_overflow=10, timeout=30 -- the same numbers Settings uses as its
    stage-01-compatible defaults (see test_defaults_match_stage01). That
    means comparing the real engine against the *default* settings would
    pass even if the pool_size=/max_overflow=/pool_timeout= lines were
    deleted from db.py, since SQLAlchemy would silently fall back to the
    same numbers. To actually exercise the wiring, override the pool env
    vars to values that disagree with SQLAlchemy's defaults, reload
    echo.db so its module-level `engine` is rebuilt from those settings,
    and assert the real engine picked them up.
    """
    import importlib

    import echo.db as db_module

    monkeypatch.setenv("DB_POOL_SIZE", "17")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "23")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "41")
    get_settings.cache_clear()

    try:
        importlib.reload(db_module)
        s = get_settings()
        assert (s.db_pool_size, s.db_max_overflow, s.db_pool_timeout) == (17, 23, 41)

        real_engine = db_module.engine
        assert real_engine.pool.size() == s.db_pool_size
        # No public accessor for these on the pool; private-attr access is
        # intentional and matches the pattern already used above.
        assert real_engine.pool._max_overflow == s.db_max_overflow
        assert real_engine.pool._timeout == s.db_pool_timeout
    finally:
        get_settings.cache_clear()
        importlib.reload(db_module)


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
