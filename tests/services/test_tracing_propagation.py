"""Stage 05c, task 2: one trace id flowing across all three hops of the
split -- gateway -> feed-svc -> posts-core -- plus the env-backed
discovery registry the gateway resolves upstream URLs through.

Wires the real gateway and feed-svc apps together over httpx's
ASGITransport, the same way test_gateway.py and test_feed_svc_read.py do,
with a stub posts-core standing in for the hydrate call (this test is
about trace id plumbing, not posts-core's own behavior, so a stub is
enough -- test_split_integration.py already covers the three real apps
together). A shared fakeredis.FakeAsyncRedis() backs both the gateway's
session store (so a login-free, directly-seeded session token is valid)
and feed-svc's timeline (seeded via echo.timeline.add_to_timeline).

Each downstream (the feed-svc app the gateway proxies to, and the stub
posts-core feed-svc hydrates from) records the `traceparent` header it
actually received, so a passing test proves the SAME trace id reached
every hop -- not just that each service independently minted one.
"""

import re

import fakeredis
import httpx
from fastapi import FastAPI, Request

from echo.sessions import RedisSessionStore
from echo.timeline import add_to_timeline
from services.discovery import resolve
from services.feed_svc.app import create_feed_app
from services.gateway.app import create_gateway_app
from services.tracing import TRACEPARENT_HEADER, parse_trace_id

POSTS_CORE_URL = "http://posts-core:8000"
FEED_SVC_URL = "http://feed-svc:8000"

TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def make_posts_core_stub(posts_by_id: dict[int, dict], received: list[dict]) -> FastAPI:
    """Stand-in for posts-core's internal batch-hydrate endpoint. Records
    the traceparent AND x-user-id headers it received on every call."""
    stub = FastAPI()

    @stub.post("/internal/posts:batch")
    async def batch_posts(body: dict, request: Request) -> list[dict]:
        received.append(
            {
                "traceparent": request.headers.get(TRACEPARENT_HEADER),
                "x_user_id": request.headers.get("x-user-id"),
            }
        )
        return [posts_by_id[pid] for pid in body["ids"] if pid in posts_by_id]

    return stub


def build_split(posts_by_id: dict[int, dict]) -> dict:
    redis = fakeredis.FakeAsyncRedis()

    posts_core_received: list[dict] = []
    posts_core_stub = make_posts_core_stub(posts_by_id, posts_core_received)

    feed_svc_app = create_feed_app()
    feed_svc_app.state.redis = redis
    feed_svc_app.state.http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=posts_core_stub), base_url=POSTS_CORE_URL
    )

    feed_svc_received: list[dict] = []

    @feed_svc_app.middleware("http")
    async def record_incoming(request: Request, call_next):
        feed_svc_received.append(
            {
                "traceparent": request.headers.get(TRACEPARENT_HEADER),
                "x_user_id": request.headers.get("x-user-id"),
            }
        )
        return await call_next(request)

    gateway_app = create_gateway_app()
    gateway_app.state.store = RedisSessionStore(redis)
    gateway_app.state.http = httpx.AsyncClient(
        mounts={
            f"all://{httpx.URL(POSTS_CORE_URL).host}": httpx.ASGITransport(app=posts_core_stub),
            f"all://{httpx.URL(FEED_SVC_URL).host}": httpx.ASGITransport(app=feed_svc_app),
        }
    )

    return {
        "redis": redis,
        "gateway": gateway_app,
        "posts_core_received": posts_core_received,
        "feed_svc_received": feed_svc_received,
    }


async def _seed_session_and_timeline(split: dict, user_id: int, post_ids: list[int]) -> str:
    store = split["gateway"].state.store
    token = await store.create(user_id)
    for score, post_id in enumerate(post_ids):
        await add_to_timeline(split["redis"], user_id=user_id, post_id=post_id, score=score, max_len=800)
    return token


def make_gateway_client(split: dict, cookies: dict | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=split["gateway"]),
        base_url="http://gateway",
        cookies=cookies,
    )


async def test_trace_id_flows_gateway_to_feed_to_posts_core():
    posts_by_id = {1: {"id": 1, "author_id": 9, "body": "hi", "image_url": None}}
    split = build_split(posts_by_id)
    token = await _seed_session_and_timeline(split, user_id=7, post_ids=[1])

    async with make_gateway_client(split, cookies={"echo_session": token}) as client:
        r = await client.get("/feed")

    assert r.status_code == 200
    assert "degraded" not in (r.json()[0] if r.json() else {})

    assert len(split["feed_svc_received"]) == 1
    assert len(split["posts_core_received"]) == 1

    feed_svc_traceparent = split["feed_svc_received"][0]["traceparent"]
    posts_core_traceparent = split["posts_core_received"][0]["traceparent"]
    assert feed_svc_traceparent is not None
    assert posts_core_traceparent is not None

    feed_svc_trace_id = parse_trace_id(feed_svc_traceparent)
    posts_core_trace_id = parse_trace_id(posts_core_traceparent)

    assert feed_svc_trace_id is not None
    assert TRACE_ID_RE.match(feed_svc_trace_id)
    assert feed_svc_trace_id == posts_core_trace_id


async def test_incoming_trace_id_is_reused():
    posts_by_id = {1: {"id": 1, "author_id": 9, "body": "hi", "image_url": None}}
    split = build_split(posts_by_id)
    token = await _seed_session_and_timeline(split, user_id=7, post_ids=[1])

    known_trace_id = "f" * 32
    known_traceparent = f"00-{known_trace_id}-{'1' * 16}-01"

    async with make_gateway_client(split, cookies={"echo_session": token}) as client:
        r = await client.get("/feed", headers={TRACEPARENT_HEADER: known_traceparent})

    assert r.status_code == 200
    posts_core_traceparent = split["posts_core_received"][0]["traceparent"]
    assert parse_trace_id(posts_core_traceparent) == known_trace_id


async def test_discovery_resolves_and_rejects():
    assert resolve("posts-core") == POSTS_CORE_URL
    assert resolve("feed-svc") == FEED_SVC_URL

    try:
        resolve("nope")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for an unknown service name")


async def test_tracing_does_not_regress_behavior():
    posts_by_id = {
        1: {"id": 1, "author_id": 9, "body": "first", "image_url": None},
        2: {"id": 2, "author_id": 9, "body": "second", "image_url": None},
    }
    split = build_split(posts_by_id)
    token = await _seed_session_and_timeline(split, user_id=7, post_ids=[1, 2])

    async with make_gateway_client(split, cookies={"echo_session": token}) as client:
        r = await client.get("/feed")

    assert r.status_code == 200
    feed = r.json()
    assert [p["id"] for p in feed] == [2, 1]
    assert all("degraded" not in post for post in feed)

    assert split["feed_svc_received"][0]["x_user_id"] == "7"
