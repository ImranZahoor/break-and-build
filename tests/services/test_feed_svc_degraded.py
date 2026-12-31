"""feed-svc degraded read path: GET /feed under posts-core failure.

Stage 05b wires a bounded timeout and a CircuitBreaker around the hydrate
call to posts-core. When the call fails (timeout, connect error, non-2xx)
or the breaker is open, feed-svc degrades gracefully: it returns the
timeline ids as stubs (`{"id": ..., "degraded": True}`) instead of 500ing
or hanging. These tests stand up the feed-svc app against a fakeredis
timeline (same pattern as test_feed_svc_read.py) and an httpx stub for
posts-core, overriding app.state.breaker with a low-threshold breaker
(and, for the recovery test, an injected fake clock) so tests run fast
and deterministically.
"""

import httpx
import fakeredis
from fastapi import FastAPI

from echo.timeline import add_to_timeline
from services.feed_svc.app import create_feed_app
from services.feed_svc.circuit import CircuitBreaker

POSTS_CORE_URL = "http://posts-core:8000"


def make_clock(start: float = 0.0):
    clock = {"t": start}
    return clock, lambda: clock["t"]


class FailingTransport(httpx.AsyncBaseTransport):
    """A transport that always raises the given exception, so we can
    simulate connection-level failures (ConnectError, TimeoutException)
    that never reach an ASGI app."""

    def __init__(self, exc: Exception):
        self._exc = exc

    async def handle_async_request(self, request):
        raise self._exc


def make_stub_posts_core(posts_by_id: dict[int, dict]):
    stub = FastAPI()
    calls: list[list[int]] = []

    @stub.post("/internal/posts:batch")
    async def batch_posts(body: dict) -> list[dict]:
        calls.append(body["ids"])
        found = [posts_by_id[post_id] for post_id in body["ids"] if post_id in posts_by_id]
        return found

    return stub, calls


def build_app(http_client: httpx.AsyncClient, breaker: CircuitBreaker | None = None) -> FastAPI:
    app = create_feed_app()
    app.state.redis = fakeredis.FakeAsyncRedis()
    app.state.http = http_client
    if breaker is not None:
        app.state.breaker = breaker
    return app


async def seed_timeline(app: FastAPI, user_id: int, ids_scores: list[tuple[int, int]]) -> None:
    for post_id, score in ids_scores:
        await add_to_timeline(app.state.redis, user_id=user_id, post_id=post_id, score=score, max_len=800)


async def get_feed(app: FastAPI, user_id: int = 7) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://feed-svc") as client:
        return await client.get("/feed", headers={"X-User-Id": str(user_id)})


async def test_healthy_feed_unchanged():
    posts_by_id = {
        30: {"id": 30, "author_id": 1, "body": "newest", "image_url": None},
        20: {"id": 20, "author_id": 1, "body": "middle", "image_url": None},
        10: {"id": 10, "author_id": 1, "body": "oldest", "image_url": None},
    }
    stub, calls = make_stub_posts_core(posts_by_id)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stub), base_url=POSTS_CORE_URL
    )
    breaker = CircuitBreaker(fail_threshold=2, reset_seconds=10)
    app = build_app(http_client, breaker)
    await seed_timeline(app, 7, [(10, 10), (20, 20), (30, 30)])

    r = await get_feed(app)

    assert r.status_code == 200
    body = r.json()
    assert [p["id"] for p in body] == [30, 20, 10]
    assert body == [posts_by_id[30], posts_by_id[20], posts_by_id[10]]
    for post in body:
        assert "degraded" not in post
    assert calls == [[30, 20, 10]]
    assert breaker.state == "closed"


async def test_hydrate_error_returns_degraded():
    http_client = httpx.AsyncClient(
        transport=FailingTransport(httpx.ConnectError("boom")), base_url=POSTS_CORE_URL
    )
    breaker = CircuitBreaker(fail_threshold=5, reset_seconds=10)
    app = build_app(http_client, breaker)
    await seed_timeline(app, 7, [(10, 10), (20, 20), (30, 30)])

    r = await get_feed(app)

    assert r.status_code == 200
    assert r.json() == [
        {"id": 30, "degraded": True},
        {"id": 20, "degraded": True},
        {"id": 10, "degraded": True},
    ]
    assert breaker.state == "closed"


async def test_timeout_returns_degraded():
    http_client = httpx.AsyncClient(
        transport=FailingTransport(httpx.TimeoutException("too slow")), base_url=POSTS_CORE_URL
    )
    breaker = CircuitBreaker(fail_threshold=5, reset_seconds=10)
    app = build_app(http_client, breaker)
    await seed_timeline(app, 7, [(1, 1)])

    r = await get_feed(app)

    assert r.status_code == 200
    assert r.json() == [{"id": 1, "degraded": True}]


async def test_breaker_open_fast_fails_without_calling():
    posts_by_id = {1: {"id": 1, "author_id": 1, "body": "x", "image_url": None}}
    stub, calls = make_stub_posts_core(posts_by_id)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stub), base_url=POSTS_CORE_URL
    )
    clock, now = make_clock()
    breaker = CircuitBreaker(fail_threshold=2, reset_seconds=10, now=now)
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == "open"

    app = build_app(http_client, breaker)
    await seed_timeline(app, 7, [(1, 1)])

    r = await get_feed(app)

    assert r.status_code == 200
    assert r.json() == [{"id": 1, "degraded": True}]
    assert calls == []


async def test_breaker_recovers_to_healthy():
    posts_by_id = {1: {"id": 1, "author_id": 1, "body": "x", "image_url": None}}
    stub, calls = make_stub_posts_core(posts_by_id)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stub), base_url=POSTS_CORE_URL
    )
    clock, now = make_clock()
    breaker = CircuitBreaker(fail_threshold=2, reset_seconds=10, now=now)
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == "open"

    app = build_app(http_client, breaker)
    await seed_timeline(app, 7, [(1, 1)])

    clock["t"] = 10.0

    r = await get_feed(app)

    assert r.status_code == 200
    assert r.json() == [posts_by_id[1]]
    assert calls == [[1]]
    assert breaker.state == "closed"
