"""Cache stampede: when a key is cold, many concurrent get_or_set calls on
that same key must not each run the loader -- that's N requests hitting the
database at once for a single cache miss. A single-flight lock inside
RedisCache.get_or_set bounds this to one loader call per app instance (the
rest wait for and reuse the result). fakeredis's async interface stands in
for a real Redis server.
"""

import asyncio

import fakeredis

from echo.cache import RedisCache


async def test_concurrent_misses_run_loader_once():
    cache = RedisCache(fakeredis.FakeAsyncRedis())
    calls = []

    async def loader():
        calls.append(1)
        await asyncio.sleep(0.05)
        return {"id": 1, "body": "hello", "like_count": 0}

    results = await asyncio.gather(
        *(cache.get_or_set("post:1", loader, ttl=60) for _ in range(20))
    )

    assert len(calls) == 1
    assert all(result == {"id": 1, "body": "hello", "like_count": 0} for result in results)
