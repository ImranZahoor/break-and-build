"""App factory. Routers for auth/posts/etc. register here in later tasks."""

from fastapi import FastAPI
from prometheus_fastapi_instrumentator import Instrumentator

from echo.cache import make_cache
from echo.config import get_settings
from echo.locking import make_drop_lock_redis
from echo.media import make_media_store
from echo.queue import make_fanout_redis
from echo.routers import auth, drops, internal, posts, social
from echo.sessions import make_session_store
from echo.sharding import make_shard_router


def create_app() -> FastAPI:
    app = FastAPI(title="echo")

    # Session store backend picked by settings.session_backend (see
    # sessions.py): "memory" (default, one per app instance) or "redis"
    # (shared across instances, the fix for horizontal scaling).
    app.state.session_store = make_session_store(get_settings())

    # Media store backend picked by settings.media_backend (see media.py):
    # "local" (default, one per app instance) or "s3" (shared across
    # instances, the fix for horizontal scaling).
    app.state.media_store = make_media_store(get_settings())

    # Read-through cache picked by settings.cache_enabled (see cache.py):
    # off by default (NoOpCache, every read hits the database, so prior
    # behavior is unchanged), or a Redis-backed cache-aside layer in front
    # of the post read.
    app.state.cache = make_cache(get_settings())

    # Fanout redis client picked by settings.fanout_enabled (see queue.py):
    # None by default (fanout off, GET /feed stays the read-time join), or
    # a Redis client POST /posts enqueues onto and GET /feed reads a
    # precomputed timeline from.
    app.state.fanout_redis = make_fanout_redis(get_settings())

    # Drop-lock redis client picked by settings.drop_lock_enabled (see
    # locking.py): None by default -- this is the standalone 4d.4 teaching
    # payload (distributed locks, fencing tokens), not wired into the
    # claim path.
    app.state.drop_lock_redis = make_drop_lock_redis(get_settings())

    # Shard router picked by settings.shard_database_urls (see
    # sharding.py): empty by default (unsharded, wraps the existing
    # primary sessionmaker unchanged), or N DSNs to route user-keyed
    # writes/reads across via consistent hashing.
    app.state.shard_router = make_shard_router(get_settings())

    app.include_router(auth.router)
    app.include_router(posts.router)
    app.include_router(social.router)
    app.include_router(drops.router)
    app.include_router(internal.router)

    # Exposes GET /metrics with the default request-duration histogram
    # (http_request_duration_seconds) plus request counts, in flight, etc.
    Instrumentator().instrument(app).expose(app)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
