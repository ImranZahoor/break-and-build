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
function without. A loader's own exceptions (e.g. an HTTPException for a
missing row) are not caught here and propagate normally.
"""

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from fastapi import Request
from redis.asyncio import Redis

from echo.config import Settings

logger = logging.getLogger(__name__)

Loader = Callable[[], Awaitable[Any]]


class Cache(Protocol):
    """Cache-aside interface. Values are JSON-serializable (dicts)."""

    async def get_or_set(self, key: str, loader: Loader, ttl: int) -> Any: ...

    async def invalidate(self, key: str) -> None: ...


class NoOpCache:
    """cache_enabled=False: always calls the loader, never touches Redis."""

    async def get_or_set(self, key: str, loader: Loader, ttl: int) -> Any:
        return await loader()

    async def invalidate(self, key: str) -> None:
        pass


class RedisCache:
    """Cache-aside, backed by redis.asyncio. See module docstring."""

    def __init__(self, client: Redis) -> None:
        self._client = client

    async def get_or_set(self, key: str, loader: Loader, ttl: int) -> Any:
        try:
            cached = await self._client.get(key)
        except Exception:
            logger.exception("cache read failed for key %r; falling back to loader", key)
            cached = None

        if cached is not None:
            try:
                return json.loads(cached)
            except Exception:
                logger.exception(
                    "cache value for key %r was unreadable; falling back to loader", key
                )

        # Loader exceptions (e.g. a 404 for a missing post) are not caught
        # here -- only cache-backend failures are meant to fail open.
        value = await loader()

        try:
            await self._client.set(key, json.dumps(value), ex=ttl)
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
