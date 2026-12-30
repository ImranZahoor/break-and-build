"""feed-svc read path: GET /feed.

feed-svc owns only the Redis timeline; it never touches Postgres. These
tests stand up the feed-svc app against a fakeredis client (seeded via
echo.timeline.add_to_timeline, the same helper the real fanout worker
uses) and a tiny stub posts-core app wired in over httpx's ASGITransport.
The stub deliberately returns hydrated posts in a scrambled order, so a
passing test proves feed-svc reorders them back to timeline order itself
rather than trusting posts-core's response order.
"""

import fakeredis
import httpx
from fastapi import FastAPI

from echo.timeline import add_to_timeline
from services.feed_svc.app import create_feed_app

POSTS_CORE_URL = "http://posts-core:8000"


def make_stub_posts_core(posts_by_id: dict[int, dict]) -> FastAPI:
    """A tiny stand-in for posts-core's POST /internal/posts:batch that
    returns the requested posts in scrambled (not request) order."""
    stub = FastAPI()

    @stub.post("/internal/posts:batch")
    async def batch_posts(body: dict) -> list[dict]:
        hydrate_stub_calls.append(body["ids"])
        found = [posts_by_id[post_id] for post_id in body["ids"] if post_id in posts_by_id]
        # Scramble: reverse plus a swap, so it's never request order.
        return list(reversed(found))

    return stub


hydrate_stub_calls: list[list[int]] = []


def build_app(posts_by_id: dict[int, dict]) -> FastAPI:
    hydrate_stub_calls.clear()
    app = create_feed_app()
    app.state.redis = fakeredis.FakeAsyncRedis()
    stub = make_stub_posts_core(posts_by_id)
    app.state.http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stub), base_url=POSTS_CORE_URL
    )
    return app


async def test_feed_returns_posts_in_timeline_order():
    posts_by_id = {
        30: {"id": 30, "author_id": 1, "body": "newest", "image_url": None},
        20: {"id": 20, "author_id": 1, "body": "middle", "image_url": None},
        10: {"id": 10, "author_id": 1, "body": "oldest", "image_url": None},
    }
    app = build_app(posts_by_id)

    for post_id, score in [(10, 10), (20, 20), (30, 30)]:
        await add_to_timeline(app.state.redis, user_id=7, post_id=post_id, score=score, max_len=800)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://feed-svc") as client:
        r = await client.get("/feed", headers={"X-User-Id": "7"})

    assert r.status_code == 200
    assert [p["id"] for p in r.json()] == [30, 20, 10]
    assert hydrate_stub_calls == [[30, 20, 10]]


async def test_feed_without_user_header_is_401():
    app = build_app({})

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://feed-svc") as client:
        r = await client.get("/feed")

    assert r.status_code == 401
    assert hydrate_stub_calls == []


async def test_empty_timeline_returns_empty():
    app = build_app({})

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://feed-svc") as client:
        r = await client.get("/feed", headers={"X-User-Id": "42"})

    assert r.status_code == 200
    assert r.json() == []
    assert hydrate_stub_calls == []
