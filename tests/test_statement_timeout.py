"""Postgres statement_timeout: bounds how long a query can hold a pooled
connection. A slow query (e.g. a runaway report) would otherwise occupy a
connection for its whole duration, starving the rest of the pool. With a
statement_timeout configured, Postgres itself cancels the query once it
runs past the bound and the connection goes back to the pool.

db_statement_timeout_ms defaults to 0 (no timeout), so default behavior is
unchanged -- this suite proves both the off-by-default path and the
non-zero cancelling path.
"""

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from echo.config import get_settings
from echo.db import build_engine

settings = get_settings()


async def test_statement_timeout_cancels_a_too_long_query():
    custom = settings.model_copy(update={"db_statement_timeout_ms": 200})
    engine = build_engine(custom)
    try:
        with pytest.raises(DBAPIError):
            async with engine.connect() as conn:
                await conn.execute(text("SELECT pg_sleep(2)"))
    finally:
        await engine.dispose()


async def test_default_zero_timeout_does_not_cancel():
    assert settings.db_statement_timeout_ms == 0
    engine = build_engine(settings)
    try:
        async with engine.connect() as conn:
            # Sleeps past what the 200ms-timeout test used above; with no
            # statement_timeout configured, Postgres must not cancel it.
            result = await asyncio.wait_for(
                conn.execute(text("SELECT pg_sleep(0.5)")), timeout=5
            )
            assert result is not None
    finally:
        await engine.dispose()
