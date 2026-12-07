"""Test harness: async Postgres session per test (disposable schema) + ASGI client."""

import uuid
from collections.abc import AsyncIterator

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from echo.config import get_settings
from echo.db import Base, get_session
from echo.main import create_app

settings = get_settings()


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    """A rolled-back AsyncSession scoped to a disposable Postgres schema per test."""
    schema = f"test_{uuid.uuid4().hex[:12]}"
    engine = create_async_engine(settings.database_url, future=True)

    async with engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))

    connection = await engine.connect()
    connection = await connection.execution_options(schema_translate_map={None: schema})
    await connection.run_sync(Base.metadata.create_all)
    transaction = await connection.begin()

    session_factory = async_sessionmaker(bind=connection, expire_on_commit=False)
    session = session_factory()

    try:
        yield session
    finally:
        await session.close()
        await transaction.rollback()
        await connection.close()
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


@pytest_asyncio.fixture
async def client(db_session: AsyncSession) -> AsyncIterator[AsyncClient]:
    """An httpx.AsyncClient bound to the app via ASGI transport, with get_session overridden."""
    app = create_app()

    async def _get_session_override() -> AsyncIterator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_session] = _get_session_override

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c
