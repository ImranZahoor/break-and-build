"""SessionStore backends: memory (default) and redis (horizontal scaling fix).

The whole point of the redis backend is cross-instance visibility: a token
created by one app process must be resolvable by a different app process
pointed at the same redis. fakeredis's async interface stands in for a real
redis server here, so this test never requires one running.
"""

import pytest
from pydantic import ValidationError

from echo.config import Settings
from echo.sessions import InMemorySessionStore, RedisSessionStore


async def test_redis_session_visible_across_store_instances():
    import fakeredis

    server = fakeredis.FakeServer()
    client_a = fakeredis.FakeAsyncRedis(server=server)
    client_b = fakeredis.FakeAsyncRedis(server=server)

    store_a = RedisSessionStore(client_a)
    store_b = RedisSessionStore(client_b)

    token = await store_a.create(user_id=42)

    assert await store_b.get(token) == 42

    await store_b.delete(token)
    assert await store_a.get(token) is None


async def test_memory_backend_still_works():
    store = InMemorySessionStore()

    token = await store.create(user_id=7)
    assert await store.get(token) == 7

    await store.delete(token)
    assert await store.get(token) is None


async def test_memory_backend_unknown_token_returns_none():
    store = InMemorySessionStore()
    assert await store.get("no-such-token") is None


def test_unknown_session_backend_rejected():
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql+asyncpg://echo:echo@localhost:5442/echo",
                  session_backend="bogus")


def test_default_session_backend_is_memory():
    settings = Settings(database_url="postgresql+asyncpg://echo:echo@localhost:5442/echo")
    assert settings.session_backend == "memory"
