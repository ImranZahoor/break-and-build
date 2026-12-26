"""Test harness: async Postgres session per test (disposable schema) + ASGI client."""

import uuid
from collections.abc import AsyncIterator

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from echo.config import Settings, get_settings
from echo.db import Base, get_read_session, get_session
from echo.main import create_app
from echo.media import make_media_store
from echo.sessions import get_user_aware_read_session
from echo.sharding import ShardRouter

settings = get_settings()

# Never actually dialed -- see `shards` below: ShardRouter's own
# constructor creates one engine per DSN, but we want each shard's engine
# bound to a schema via schema_translate_map instead, so this placeholder
# DSN only exists to get a real ShardRouter instance (correct ring and
# shard_count) out of the public constructor before its engines/
# sessionmakers are swapped for the schema-bound ones.
_UNUSED_SHARD_DSN = "postgresql+asyncpg://unused:unused@shard.invalid/db"


@pytest_asyncio.fixture
async def pg_schema() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A sessionmaker bound to a disposable, COMMITTED Postgres schema.

    Unlike `db_session`, this does not wrap the test in one outer,
    uncommitted transaction -- the schema and its tables are created and
    committed up front, so independent sessions opened from the returned
    sessionmaker are genuinely separate connections/transactions that can
    see each other's committed writes. That's what makes it possible to
    demonstrate a real cross-connection race (see test_drop_race.py);
    `db_session`'s single shared, never-committed transaction cannot.
    """
    schema = f"test_{uuid.uuid4().hex[:12]}"
    engine = create_async_engine(
        settings.database_url,
        future=True,
        execution_options={"schema_translate_map": {None: schema}},
    )

    async with engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        yield maker
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


@pytest_asyncio.fixture
async def shards() -> AsyncIterator[tuple[ShardRouter, list[str]]]:
    """A 3-shard `ShardRouter` over 3 disposable, COMMITTED Postgres schemas.

    Like `pg_schema`, each shard's schema and tables are created and
    committed up front (not wrapped in one rolled-back transaction), so
    sessions opened from the router's sessionmakers are genuinely separate
    connections that see each other's committed writes -- what makes it
    possible to check which shard's schema a row actually landed in.

    Independent of `db_session`/`client`: the router here has nothing to
    do with the unsharded app's primary database.
    """
    n = 3
    schemas = [f"test_shard_{uuid.uuid4().hex[:12]}" for _ in range(n)]
    engines = [
        create_async_engine(
            settings.database_url,
            future=True,
            execution_options={"schema_translate_map": {None: schema}},
        )
        for schema in schemas
    ]

    for engine, schema in zip(engines, schemas):
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.run_sync(Base.metadata.create_all)

    sessionmakers = [
        async_sessionmaker(engine, expire_on_commit=False) for engine in engines
    ]

    # Build a real ShardRouter (correct ring, shard_count == n) via its
    # public constructor, then swap in the schema-bound engines/
    # sessionmakers in place of the ones it built from the placeholder
    # DSN -- those were never connected (create_async_engine is lazy), so
    # disposing them is a cheap no-op.
    router = ShardRouter([_UNUSED_SHARD_DSN] * n, unsharded_factory=object())
    for placeholder_engine in router._engines:
        await placeholder_engine.dispose()
    router._engines = engines
    router._sessionmakers = sessionmakers

    try:
        yield router, schemas
    finally:
        for engine, schema in zip(engines, schemas):
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await engine.dispose()


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    """A rolled-back AsyncSession scoped to a disposable Postgres schema per test."""
    schema = f"test_{uuid.uuid4().hex[:12]}"
    engine = create_async_engine(settings.database_url, future=True)

    async with engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))

    try:
        connection = await engine.connect()
        connection = await connection.execution_options(
            schema_translate_map={None: schema}
        )
        # Begin the transaction BEFORE issuing DDL: running create_all first
        # would autobegin, and the later explicit begin() would then raise
        # InvalidRequestError. The session joins this transaction via a
        # savepoint, so a test's commit() stays contained and teardown's
        # rollback() reverts everything.
        transaction = await connection.begin()
        await connection.run_sync(Base.metadata.create_all)

        session_factory = async_sessionmaker(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        session = session_factory()

        try:
            yield session
        finally:
            await session.close()
            await transaction.rollback()
            await connection.close()
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


@pytest_asyncio.fixture
async def client(db_session: AsyncSession, tmp_path) -> AsyncIterator[AsyncClient]:
    """An httpx.AsyncClient bound to the app via ASGI transport.

    Overrides `get_session`/`get_read_session`/`get_user_aware_read_session`
    (all three to the same per-test db session, since tests have no second
    database) and `get_settings` (so `media_dir` points at a per-test tmp
    dir -- the suite must never write into the repo's real media directory).

    `get_user_aware_read_session` (sessions.py's read-your-writes dependency)
    must be overridden here too, or it would fall through to its real body
    and bind to the module-level primary/replica engines -- the real
    database, not this test's disposable schema -- for every route that
    uses it (the feed, a post, /me).
    """
    app = create_app()

    async def _get_session_override() -> AsyncIterator[AsyncSession]:
        yield db_session

    def _get_settings_override() -> Settings:
        return settings.model_copy(update={"media_dir": tmp_path})

    app.dependency_overrides[get_session] = _get_session_override
    app.dependency_overrides[get_read_session] = _get_session_override
    app.dependency_overrides[get_user_aware_read_session] = _get_session_override
    app.dependency_overrides[get_settings] = _get_settings_override

    # create_app() already built app.state.media_store from the real,
    # un-overridden settings (local backend pointed at the repo's "media"
    # dir). Rebuild it from the tmp_path-scoped settings so tests never
    # write into that real directory.
    app.state.media_store = make_media_store(_get_settings_override())

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


@pytest_asyncio.fixture
async def as_user(client: AsyncClient) -> AsyncClient:
    """`client`, but signed up + logged in as a fresh user (session cookie set)."""
    username = f"user_{uuid.uuid4().hex[:12]}"
    password = "secret123"

    r = await client.post("/auth/signup", json={"username": username, "password": password})
    assert r.status_code == 201

    r = await client.post("/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200

    return client
