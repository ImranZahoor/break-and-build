"""Read-through, cache-aside layer for reads that are far more frequent than
they change, backed by Redis (redis.asyncio) -- the same client library and
`redis_url` wiring sessions.py already uses.

Stage-04a (replicas) spread read load across more database instances;
caching removes the read from the database entirely once a value is warm.
The first design here, matching `sessions.py`'s `SessionStore` pattern, is a
`Cache` protocol with two implementations picked by `Settings.cache_enabled`
via `make_cache()`:

- `NoOpCache` (the default): always calls the loader, never touches Redis,
  so with caching off behavior -- and every test written before this stage
  -- is unchanged.
- `RedisCache`: cache-aside. `get_or_set` returns a cached value if present,
  otherwise calls the (async) loader, stores the JSON-serialized result
  with a TTL, and returns it. `invalidate` deletes a key so the next read
  misses and reloads from the database.

Fail open: any Redis operation (get/set/delete) that raises is logged and
swallowed. A cache outage must degrade to "every read hits the database"
(the pre-cache behavior), never to a 500 -- the cache is an optimization
layered on top of the database, not a dependency the request path can't
function without. A loader's own exceptions propagate normally and are not
swallowed -- with one deliberate exception (see "Negative caching" below):
`NotFound` is inspected so it can be cached, but it is always re-raised,
never turned into a return value.

Single-flight: a cold or just-expired hot key draws many concurrent
requests at once. Without coordination, `get_or_set` runs the loader once
per request -- a thundering herd hitting the database simultaneously for
what is logically one cache fill. `RedisCache` keeps an in-process
`asyncio.Lock` per key: the first caller to miss acquires the key's lock
and runs the loader; every other concurrent caller for that same key blocks
on the same lock instead of also calling the loader. Once the lock is
free, each waiter re-checks the cache before deciding to call the loader
itself, since the holder will have just populated it. This bounds the herd
to one loader call per key *per app instance*. It does not coordinate
across instances -- with several app instances behind a load balancer, each
instance's first miss still runs the loader once, so N instances means up
to N loader calls, not one. Closing that gap needs a distributed lock (e.g.
Redis `SET key NX` with a lease, or `redis-py`'s `Lock`) coordinating across
instances; that's the production extension, out of scope for this teaching
stage. The per-key lock dict also just grows for the process lifetime
(never evicted) -- fine for a teaching stage with a bounded key space, but
a production version would want to drop a key's lock once its waiters are
done with it.

Negative caching (cache penetration): a key that has no value -- a post id
that doesn't exist -- is not a cache concern by default, since there's
nothing to store; every request for it misses and falls through to the
loader, which means the database sees every single request for a key that
will *never* resolve. A loader signals "no value for this key" by raising
`NotFound`. When a caller passes `negative_ttl`, a `NotFound` from the
loader is itself cached (as a marker distinct from any real value -- see
`_NEGATIVE_MARKER`) for that TTL, and `get_or_set` raises `NotFound` to the
caller either way. The next call for the same key within `negative_ttl`
sees the marker and raises `NotFound` again without running the loader at
all, bounding the herd the same way single-flight bounds a positive miss.
Without a `negative_ttl` (the default, `None`), a `NotFound` just
propagates and is never cached -- existing callers are unaffected. The
negative entry is bounded by its own (short) TTL and is removed by
`invalidate` like any other key, so it can never permanently mask a value
that becomes real later.

TTL jitter (cache avalanche): every write -- positive or negative -- spreads
its actual TTL by up to `_JITTER_FRACTION` (see `_jittered_ttl`) around the
requested value, so a batch of entries set at the same moment (e.g. warming
many keys together) don't all land on the exact same absolute expiry and
then all miss, and hit the database, at the exact same instant.
"""

import asyncio
import json
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from fastapi import Request
from redis.asyncio import Redis

from echo.config import Settings

logger = logging.getLogger(__name__)

Loader = Callable[[], Awaitable[Any]]

# Marker stored for a negatively-cached key. Real cached values are always
# JSON objects (dicts, per the Cache protocol below); this is a JSON string,
# so it can never be confused with -- or deserialize into -- a real value.
_NEGATIVE_MARKER = "__echo_cache_not_found__"

# Bounded +/- spread applied to every TTL on write (see _jittered_ttl).
_JITTER_FRACTION = 0.1


def _jittered_ttl(ttl: int) -> int:
    """Spread `ttl` by up to +/- `_JITTER_FRACTION` of itself, so entries
    written around the same time don't all expire at the same absolute
    instant (cache avalanche). Bounded and always at least 1 second."""
    spread = ttl * _JITTER_FRACTION
    return max(1, round(ttl + random.uniform(-spread, spread)))


class NotFound(Exception):
    """Raised by a loader to signal "no value exists for this key" (e.g. a
    missing database row). `get_or_set` re-raises this both on a fresh miss
    and on a negative-cache hit, so callers always see the same exception
    regardless of whether the database or the cache answered. Cache.py
    stays protocol-agnostic -- translating this into an HTTP 404 (or
    whatever else "not found" means) is the caller's job."""


class Cache(Protocol):
    """Cache-aside interface. Values are JSON-serializable (dicts)."""

    async def get_or_set(
        self, key: str, loader: Loader, ttl: int, *, negative_ttl: int | None = None
    ) -> Any: ...

    async def invalidate(self, key: str) -> None: ...


class NoOpCache:
    """cache_enabled=False: always calls the loader, never touches Redis."""

    async def get_or_set(
        self, key: str, loader: Loader, ttl: int, *, negative_ttl: int | None = None
    ) -> Any:
        return await loader()

    async def invalidate(self, key: str) -> None:
        pass


class RedisCache:
    """Cache-aside, backed by redis.asyncio. See module docstring."""

    def __init__(self, client: Redis) -> None:
        self._client = client
        # Per-key single-flight locks, in-process only. See module
        # docstring: this bounds the herd to one loader call per key per
        # app instance, not across instances.
        self._locks: dict[str, asyncio.Lock] = {}

    async def _read(self, key: str) -> Any | None:
        """Return the cached value for key, or None on a miss/unreadable
        value/backend failure (all of which fall back to the loader)."""
        try:
            cached = await self._client.get(key)
        except Exception:
            logger.exception("cache read failed for key %r; falling back to loader", key)
            return None

        if cached is None:
            return None

        try:
            return json.loads(cached)
        except Exception:
            logger.exception(
                "cache value for key %r was unreadable; falling back to loader", key
            )
            return None

    async def get_or_set(
        self, key: str, loader: Loader, ttl: int, *, negative_ttl: int | None = None
    ) -> Any:
        cached = await self._read(key)
        if cached == _NEGATIVE_MARKER:
            raise NotFound()
        if cached is not None:
            return cached

        # Miss: single-flight on a per-key lock so N concurrent misses for
        # the same key run the loader once, not N times. Everyone else
        # waits here instead of also calling the loader.
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            # Re-check: whoever held the lock before us may have just
            # populated the cache (positively or negatively), in which
            # case the loader need not run again.
            cached = await self._read(key)
            if cached == _NEGATIVE_MARKER:
                raise NotFound()
            if cached is not None:
                return cached

            # Loader exceptions other than NotFound (e.g. a database
            # outage) are not caught here -- only cache-backend failures
            # are meant to fail open.
            try:
                value = await loader()
            except NotFound:
                if negative_ttl is not None:
                    try:
                        await self._client.set(
                            key,
                            json.dumps(_NEGATIVE_MARKER),
                            ex=_jittered_ttl(negative_ttl),
                        )
                    except Exception:
                        logger.exception("cache negative write failed for key %r", key)
                raise

            try:
                await self._client.set(key, json.dumps(value), ex=_jittered_ttl(ttl))
            except Exception:
                logger.exception("cache write failed for key %r", key)

            return value

    async def invalidate(self, key: str) -> None:
        try:
            await self._client.delete(key)
        except Exception:
            logger.exception("cache invalidate failed for key %r", key)


def make_cache(settings: Settings) -> Cache:
    """Build the Cache the given settings select."""
    if settings.cache_enabled:
        client = Redis.from_url(settings.redis_url)
        return RedisCache(client)
    return NoOpCache()


def get_cache(request: Request) -> Cache:
    return request.app.state.cache


def post_cache_key(post_id: int) -> str:
    """The cache key for a single post's GET response (posts.py's
    `get_post`). Shared with social.py so the like/unlike writes that
    change a post's `like_count` invalidate the same key."""
    return f"post:{post_id}"
