"""feed-svc: owns only the per-user timeline (a Redis sorted set, see
echo.timeline) and serves `GET /feed`. It never touches Postgres or the
social graph -- it reads the timeline from Redis and hydrates post bodies
by calling posts-core's bulk endpoint (`POST /internal/posts:batch`) over
HTTP. This is the split's whole point: the two services share no database,
only a narrow HTTP contract.

`app.state.redis` and `app.state.http` are built from config.py by
default, but a test can overwrite either (e.g. a fakeredis client, or an
httpx.AsyncClient wired to an ASGITransport stub) before issuing requests.
"""

from typing import Annotated

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from redis.asyncio import Redis

from echo.timeline import read_timeline
from services.tracing import (
    TraceMiddleware,
    configure_logging,
    current_trace_id,
    propagation_header,
)

from .circuit import CircuitBreaker
from .config import (
    BREAKER_FAIL_THRESHOLD,
    BREAKER_RESET_SECONDS,
    HYDRATE_TIMEOUT_SECONDS,
    POSTS_CORE_URL,
    REDIS_URL,
)


def get_redis(request: Request) -> Redis:
    return request.app.state.redis


def get_http(request: Request) -> httpx.AsyncClient:
    return request.app.state.http


def get_breaker(request: Request) -> CircuitBreaker:
    return request.app.state.breaker


def create_feed_app() -> FastAPI:
    configure_logging()
    app = FastAPI(title="feed-svc")
    app.state.redis = Redis.from_url(REDIS_URL)
    app.state.http = httpx.AsyncClient(base_url=POSTS_CORE_URL)
    app.state.breaker = CircuitBreaker(BREAKER_FAIL_THRESHOLD, BREAKER_RESET_SECONDS)
    app.add_middleware(TraceMiddleware, service="feed-svc")

    @app.get("/feed")
    async def get_feed(
        request: Request,
        x_user_id: Annotated[str | None, Header()] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        cursor: int | None = None,
    ) -> list[dict]:
        if x_user_id is None:
            raise HTTPException(status_code=401, detail="missing X-User-Id header")
        user_id = int(x_user_id)

        redis = get_redis(request)
        http = get_http(request)
        breaker = get_breaker(request)

        ids = await read_timeline(redis, user_id, limit, cursor)
        if not ids:
            return []

        if not breaker.allow():
            return [{"id": post_id, "degraded": True} for post_id in ids]

        try:
            trace_id = current_trace_id()
            response = await http.post(
                "/internal/posts:batch",
                json={"ids": ids},
                timeout=HYDRATE_TIMEOUT_SECONDS,
                headers=propagation_header(trace_id) if trace_id is not None else None,
            )
            response.raise_for_status()
        except httpx.HTTPError:
            breaker.record_failure()
            return [{"id": post_id, "degraded": True} for post_id in ids]

        breaker.record_success()
        posts_by_id = {post["id"]: post for post in response.json()}

        return [posts_by_id[post_id] for post_id in ids if post_id in posts_by_id]

    return app
