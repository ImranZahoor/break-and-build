"""Cache-aside layer (cache.py): get_or_set on a miss calls the loader and
stores the result; a hit skips the loader; invalidate forces the next read
to reload; a disabled cache never touches Redis at all; and a Redis backend
failure fails open -- get_or_set still returns the loader's result instead
of surfacing an error. fakeredis's async interface stands in for a real
redis server, so these tests never require one running.
"""

import fakeredis
import pytest
from pydantic import ValidationError

from echo.cache import NoOpCache, RedisCache, make_cache
from echo.config import Settings

DATABASE_URL = "postgresql+asyncpg://echo:echo@localhost:5442/echo"


class BrokenRedis:
    """Stands in for a Redis client whose connection is down: every call
    raises, the way redis.asyncio does on a dropped connection."""

    async def get(self, key):
        raise ConnectionError("redis unavailable")

    async def set(self, key, value, ex=None):
        raise ConnectionError("redis unavailable")

    async def delete(self, key):
        raise ConnectionError("redis unavailable")


async def test_cache_miss_then_hit():
    cache = RedisCache(fakeredis.FakeAsyncRedis())
    calls = []

    async def loader():
        calls.append(1)
        return {"id": 1, "body": "hello", "like_count": 0}

    first = await cache.get_or_set("post:1", loader, ttl=60)
    second = await cache.get_or_set("post:1", loader, ttl=60)

    assert first == {"id": 1, "body": "hello", "like_count": 0}
    assert second == first
    assert len(calls) == 1


async def test_invalidate_forces_reload():
    cache = RedisCache(fakeredis.FakeAsyncRedis())
    calls = []

    async def loader():
        calls.append(1)
        return {"id": 1, "like_count": len(calls)}

    await cache.get_or_set("post:1", loader, ttl=60)
    await cache.invalidate("post:1")
    await cache.get_or_set("post:1", loader, ttl=60)

    assert len(calls) == 2


async def test_disabled_cache_always_calls_loader():
    settings = Settings(database_url=DATABASE_URL, cache_enabled=False)
    cache = make_cache(settings)
    assert isinstance(cache, NoOpCache)

    calls = []

    async def loader():
        calls.append(1)
        return {"id": 1}

    await cache.get_or_set("post:1", loader, ttl=60)
    await cache.get_or_set("post:1", loader, ttl=60)

    assert len(calls) == 2


async def test_cache_fails_open_on_backend_error():
    cache = RedisCache(BrokenRedis())
    calls = []

    async def loader():
        calls.append(1)
        return {"id": 1, "like_count": 3}

    result = await cache.get_or_set("post:1", loader, ttl=60)

    assert result == {"id": 1, "like_count": 3}
    assert len(calls) == 1

    # invalidate on a broken backend must also fail open (no raise).
    await cache.invalidate("post:1")


def test_default_cache_disabled():
    settings = Settings(database_url=DATABASE_URL)
    assert settings.cache_enabled is False
    assert settings.cache_ttl_seconds == 60


def test_cache_ttl_must_be_positive():
    with pytest.raises(ValidationError):
        Settings(database_url=DATABASE_URL, cache_ttl_seconds=0)
