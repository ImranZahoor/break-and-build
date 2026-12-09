"""Negative caching and TTL jitter: two more cache failure modes beyond a
plain miss.

Cache penetration: a request for a key that never has a value (a missing
post) always misses the cache and falls through to the loader -- repeated
requests for the same missing key hit the database every time. Negative
caching closes this by remembering "not found" for a short, separate TTL so
repeated misses for the same missing key are served from the cache instead.

Cache avalanche: a batch of entries written at the same moment (e.g. warming
many posts) that all share one absolute TTL will all expire at that same
instant, so the next read for any of them misses simultaneously and
stampedes the database together. TTL jitter spreads each entry's actual
expiry by a bounded random amount so a batch doesn't expire as one.

fakeredis's async interface stands in for a real Redis server.
"""

import fakeredis

from echo.cache import NotFound, RedisCache


async def test_missing_key_is_negatively_cached():
    cache = RedisCache(fakeredis.FakeAsyncRedis())
    calls = []

    async def loader():
        calls.append(1)
        raise NotFound()

    for _ in range(5):
        try:
            await cache.get_or_set("post:999", loader, ttl=60, negative_ttl=5)
        except NotFound:
            pass
        else:
            raise AssertionError("expected NotFound to propagate")

    # Five requests for the same missing key within the negative TTL: the
    # loader (the stand-in for a database query) ran exactly once.
    assert len(calls) == 1


async def test_negative_entry_does_not_mask_a_later_real_value():
    cache = RedisCache(fakeredis.FakeAsyncRedis())
    calls = []

    async def missing_loader():
        calls.append("miss")
        raise NotFound()

    async def real_loader():
        calls.append("hit")
        return {"id": 1, "body": "now it exists", "like_count": 0}

    try:
        await cache.get_or_set("post:1", missing_loader, ttl=60, negative_ttl=5)
    except NotFound:
        pass
    else:
        raise AssertionError("expected NotFound to propagate")

    # Still within the negative TTL: served from the negative cache, no
    # loader call, and still NotFound -- the entry hasn't been invalidated
    # or expired yet.
    try:
        await cache.get_or_set("post:1", real_loader, ttl=60, negative_ttl=5)
    except NotFound:
        pass
    else:
        raise AssertionError("expected the cached negative entry to still win")
    assert calls == ["miss"]

    # Once the negative entry is invalidated (standing in for "it expired"),
    # the key is readable again and the now-real value is served.
    await cache.invalidate("post:1")
    result = await cache.get_or_set("post:1", real_loader, ttl=60, negative_ttl=5)

    assert result == {"id": 1, "body": "now it exists", "like_count": 0}
    assert calls == ["miss", "hit"]


async def test_negative_marker_is_not_a_valid_cached_value():
    # A negative entry must never be returned to a caller as if it were a
    # real value -- it's always surfaced as NotFound, not as some dict a
    # caller could mistake for post data.
    cache = RedisCache(fakeredis.FakeAsyncRedis())

    async def missing_loader():
        raise NotFound()

    try:
        await cache.get_or_set("post:42", missing_loader, ttl=60, negative_ttl=5)
    except NotFound:
        pass

    async def unexpected_loader():
        raise AssertionError("loader should not run: the negative entry should hit")

    try:
        result = await cache.get_or_set("post:42", unexpected_loader, ttl=60, negative_ttl=5)
    except NotFound:
        pass
    else:
        raise AssertionError(f"expected NotFound, got a value: {result!r}")


async def test_ttl_has_jitter():
    cache = RedisCache(fakeredis.FakeAsyncRedis())

    async def loader():
        return {"id": 1}

    # Write many entries "at the same time" with the same nominal TTL, the
    # way a batch warm would. If jitter is working, they don't all land on
    # the exact same absolute expiry.
    for i in range(30):
        await cache.get_or_set(f"post:{i}", loader, ttl=100)

    ttls = {await cache._client.ttl(f"post:{i}") for i in range(30)}

    assert len(ttls) > 1, f"expected spread in TTLs, got identical values: {ttls}"
    # Bounded: jitter must not blow past a sane spread around the nominal
    # TTL (documented in cache.py as +/- _JITTER_FRACTION, 10%, of it).
    assert all(85 <= t <= 115 for t in ttls)


async def test_negative_ttl_also_has_jitter():
    cache = RedisCache(fakeredis.FakeAsyncRedis())

    async def missing_loader():
        raise NotFound()

    for i in range(30):
        try:
            await cache.get_or_set(f"missing:{i}", missing_loader, ttl=60, negative_ttl=10)
        except NotFound:
            pass

    ttls = {await cache._client.ttl(f"missing:{i}") for i in range(30)}

    assert len(ttls) > 1, f"expected spread in negative TTLs, got: {ttls}"
    assert all(8 <= t <= 12 for t in ttls)
