"""Read-your-writes: a user's read immediately after their own write must
not be served by a lagging replica.

Task 2 routed every read-only route to a replica engine when one is
configured, and every write to the primary. The gap: a user who just wrote
(a post, a signup+login) and then immediately reads can land on a replica
that hasn't caught up yet and either miss their own fresh data or -- worse,
for the auth lookup behind `current_user_read` -- get a false 401.

These tests don't need a real second database to prove the routing itself
(same approach as test_read_routing.py): `echo.db.async_session_factory`
and `echo.db.read_session_factory` are monkeypatched to two distinct
sessionmakers, each wrapped so that calling it records which one ("primary"
or "replica") a request actually used. Both sessionmakers are bound to
engines pointed at the *same* schema, so the only thing under test is which
one gets picked, not whether data is reachable.
"""

import uuid
from collections.abc import AsyncIterator

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from echo import db as db_module
from echo.config import get_settings
from echo.main import create_app
from echo.models import User

settings = get_settings()


@pytest_asyncio.fixture
async def rw_env(monkeypatch, tmp_path) -> AsyncIterator[tuple]:
    """A fresh app wired to two distinct engines (both pointed at the same
    ephemeral schema) plus a `calls` list recording which one ("primary" /
    "replica") each request's read dependency actually invoked.

    Unlike the `client`/`db_session` fixtures in conftest.py, this does NOT
    override get_session/get_read_session/get_user_aware_read_session --
    those must run for real so the routing decision under test actually
    executes.
    """
    schema = f"test_{uuid.uuid4().hex[:12]}"
    primary_engine = create_async_engine(
        settings.database_url,
        future=True,
        execution_options={"schema_translate_map": {None: schema}},
    )
    replica_engine = create_async_engine(
        settings.database_url,
        future=True,
        execution_options={"schema_translate_map": {None: schema}},
    )

    async with primary_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await conn.run_sync(db_module.Base.metadata.create_all)

    primary_factory = async_sessionmaker(primary_engine, expire_on_commit=False)
    replica_factory = async_sessionmaker(replica_engine, expire_on_commit=False)

    calls: list[str] = []

    def _spy(factory, label):
        def make():
            calls.append(label)
            return factory()

        return make

    monkeypatch.setattr(db_module, "async_session_factory", _spy(primary_factory, "primary"))
    monkeypatch.setattr(db_module, "read_session_factory", _spy(replica_factory, "replica"))

    def _settings_override():
        return settings.model_copy(update={"media_dir": tmp_path})

    app = create_app()
    app.dependency_overrides[get_settings] = _settings_override

    try:
        yield app, calls, primary_factory
    finally:
        async with primary_engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await primary_engine.dispose()
        await replica_engine.dispose()


def _make_client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


async def test_author_reads_own_fresh_write_from_primary(rw_env):
    app, calls, _primary_factory = rw_env

    async with _make_client(app) as client:
        username = f"user_{uuid.uuid4().hex[:12]}"
        password = "secret123"
        r = await client.post("/auth/signup", json={"username": username, "password": password})
        assert r.status_code == 201
        r = await client.post("/auth/login", json={"username": username, "password": password})
        assert r.status_code == 200

        calls.clear()
        r = await client.post("/posts", data={"body": "fresh post"})
        assert r.status_code == 201
        post_id = r.json()["id"]

        calls.clear()
        r = await client.get(f"/posts/{post_id}")
        assert r.status_code == 200
        # The fresh write is visible...
        assert r.json()["body"] == "fresh post"
        # ...because this read was served by the primary, not the replica.
        assert calls == ["primary"]


async def test_other_users_still_read_from_replica(rw_env):
    app, calls, primary_factory = rw_env

    async with _make_client(app) as author_client:
        username = f"user_{uuid.uuid4().hex[:12]}"
        password = "secret123"
        await author_client.post(
            "/auth/signup", json={"username": username, "password": password}
        )
        await author_client.post(
            "/auth/login", json={"username": username, "password": password}
        )

        calls.clear()
        r = await author_client.post("/posts", data={"body": "someone else's post"})
        assert r.status_code == 201
        post_id = r.json()["id"]

    # A second user, inserted directly and given a session token without
    # going through signup/login, has no recent-write marker of their own.
    async with primary_factory() as setup_session:
        other = User(
            username=f"other_{uuid.uuid4().hex[:12]}", password_hash="irrelevant-hash"
        )
        setup_session.add(other)
        await setup_session.commit()
        await setup_session.refresh(other)
        other_id = other.id

    token = await app.state.session_store.create(other_id)

    async with _make_client(app) as other_client:
        other_client.cookies.set("echo_session", token)

        calls.clear()
        r = await other_client.get(f"/posts/{post_id}")
        assert r.status_code == 200
        assert calls == ["replica"]


async def test_follower_reads_own_feed_from_primary_after_follow(rw_env):
    app, calls, primary_factory = rw_env

    async with primary_factory() as setup_session:
        author = User(
            username=f"author_{uuid.uuid4().hex[:12]}", password_hash="irrelevant-hash"
        )
        setup_session.add(author)
        await setup_session.commit()
        await setup_session.refresh(author)
        author_id = author.id

    async with _make_client(app) as client:
        username = f"follower_{uuid.uuid4().hex[:12]}"
        password = "secret123"
        r = await client.post("/auth/signup", json={"username": username, "password": password})
        assert r.status_code == 201
        r = await client.post("/auth/login", json={"username": username, "password": password})
        assert r.status_code == 200

        calls.clear()
        r = await client.post(f"/users/{author_id}/follow")
        assert r.status_code == 204

        calls.clear()
        r = await client.get("/feed")
        assert r.status_code == 200
        # The follow this user just made was served by the primary, not
        # the replica.
        assert calls == ["primary"]


async def test_signup_login_then_me_resolves_against_primary(rw_env):
    app, calls, _primary_factory = rw_env

    async with _make_client(app) as client:
        username = f"user_{uuid.uuid4().hex[:12]}"
        password = "secret123"
        r = await client.post("/auth/signup", json={"username": username, "password": password})
        assert r.status_code == 201
        r = await client.post("/auth/login", json={"username": username, "password": password})
        assert r.status_code == 200

        calls.clear()
        r = await client.get("/me")
        # The auth lookup behind current_user_read must not 401 just
        # because the user's row hasn't reached a lagging replica yet.
        assert r.status_code == 200
        assert r.json()["username"] == username
        assert calls == ["primary"]
