"""Stage 05a, task 5: the cross-service integration test.

Tasks 1-4 built three separate ASGI apps -- posts-core (`echo.main.
create_app`, the existing monolith, now also serving `POST /internal/
posts:batch`), feed-svc (`services.feed_svc.app.create_feed_app`), and the
gateway (`services.gateway.app.create_gateway_app`) -- plus the saga that
moves a post from posts-core's Postgres into feed-svc's Redis timeline
(`services.posts_core.relay.relay_fanout` the producer,
`services.feed_svc.worker.apply_timeline_write` the consumer). Every
other test in this split (test_gateway.py, test_feed_svc_read.py,
test_split_saga.py) exercises exactly one of those pieces at a time,
against stubs for its neighbors.

This test is the only one that wires all three real apps together and
drives a request through the front door (the gateway) to prove the whole
split actually composes: a signup/login/follow/post flow through the
gateway to posts-core, an *empty* feed immediately after (proof that the
post write and the timeline write are not one transaction -- posts-core's
Postgres and feed-svc's Redis are separate stores with no shared
transaction boundary), then the saga run by hand, then a feed read
through the gateway that finally sees the post, hydrated.

Everything shares one fakeredis.FakeAsyncRedis() (standing in for the
compose profile's one `redis` service -- sessions, the `timeline:writes`
stream, and the timeline itself all live there) and one test Postgres
session (`db_session`, standing in for posts-core's `db` -- feed-svc and
the gateway never touch Postgres at all). Three real `FastAPI` apps are
wired together entirely in-process via `httpx.ASGITransport`, mirroring
the dual-write break/fix demo in stage-05a-findings.md but exercised here
as an assertion instead of eyeballed output.
"""

import uuid
from collections.abc import AsyncIterator

import fakeredis
import httpx
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from echo.config import Settings, get_settings
from echo.db import get_read_session, get_session
from echo.main import create_app
from echo.media import make_media_store
from echo.queue import ack, ensure_group, read_group
from echo.sessions import RedisSessionStore, get_user_aware_read_session
from services.common import TIMELINE_WRITES_GROUP, TIMELINE_WRITES_STREAM
from services.feed_svc.app import create_feed_app
from services.feed_svc.worker import apply_timeline_write
from services.gateway.app import create_gateway_app
from services.posts_core.relay import relay_fanout

# The hostnames gateway/config.py and feed_svc/config.py default to --
# unused for real DNS here, just the keys httpx's `mounts` dict matches
# requests against (see test_gateway.py's build_app for the same trick).
POSTS_CORE_URL = "http://posts-core:8000"
FEED_SVC_URL = "http://feed-svc:8000"


def build_posts_core_app(db_session: AsyncSession, redis: fakeredis.FakeAsyncRedis, tmp_path) -> FastAPI:
    """posts-core, wired the same way tests/conftest.py's `client` fixture
    wires the monolith -- one test Postgres session behind every read/
    write dependency, a tmp_path media store -- plus two differences this
    split's saga needs: `fanout_enabled=True` (so `POST /posts` actually
    writes an Outbox row for `relay_fanout` to find) and a session store
    forced onto the shared fakeredis (standing in for `SESSION_BACKEND=
    redis` in the compose profile -- the gateway validates the same
    `echo_session` tokens posts-core's login/signup create, which only
    works if both sides are reading and writing the same Redis)."""
    settings = get_settings()
    app = create_app()

    async def _get_session_override() -> AsyncIterator[AsyncSession]:
        yield db_session

    def _get_settings_override() -> Settings:
        return settings.model_copy(update={"media_dir": tmp_path, "fanout_enabled": True})

    app.dependency_overrides[get_session] = _get_session_override
    app.dependency_overrides[get_read_session] = _get_session_override
    app.dependency_overrides[get_user_aware_read_session] = _get_session_override
    app.dependency_overrides[get_settings] = _get_settings_override
    app.state.media_store = make_media_store(_get_settings_override())

    # Direct state override (see app.py's module docstring) rather than
    # routing through Settings.session_backend/redis_url -- this is the
    # same shared fakeredis instance the gateway's store and feed-svc's
    # timeline are about to be pointed at below.
    app.state.session_store = RedisSessionStore(redis)
    return app


def build_feed_svc_app(posts_core_app: FastAPI, redis: fakeredis.FakeAsyncRedis) -> FastAPI:
    """feed-svc, pointed at the shared fakeredis for its timeline reads
    and at posts-core's *real* app (not a stub, unlike test_feed_svc_read.
    py) over ASGITransport for its bulk-hydrate call -- feed-svc genuinely
    never touches Postgres; it reaches post bodies only through posts-
    core's HTTP contract, exactly as it would over the network in the
    compose profile."""
    app = create_feed_app()
    app.state.redis = redis
    app.state.http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=posts_core_app), base_url=POSTS_CORE_URL
    )
    return app


def build_gateway_app(
    posts_core_app: FastAPI, feed_svc_app: FastAPI, redis: fakeredis.FakeAsyncRedis
) -> FastAPI:
    """The gateway, mounted over both real apps (one ASGITransport per
    upstream host, since the gateway's client talks to two different
    bases) with its session store forced onto the same shared fakeredis
    posts-core's login/signup just wrote tokens into."""
    app = create_gateway_app()
    app.state.store = RedisSessionStore(redis)
    app.state.http = httpx.AsyncClient(
        mounts={
            f"all://{httpx.URL(POSTS_CORE_URL).host}": httpx.ASGITransport(app=posts_core_app),
            f"all://{httpx.URL(FEED_SVC_URL).host}": httpx.ASGITransport(app=feed_svc_app),
        }
    )
    return app


@pytest_asyncio.fixture
async def split_apps(db_session: AsyncSession, tmp_path) -> AsyncIterator[dict]:
    """The whole split, wired together: one shared fakeredis standing in
    for the compose profile's `redis` service, one shared Postgres session
    standing in for posts-core's `db`, three real apps (posts-core, feed-
    svc, gateway) composed over ASGITransport instead of real sockets."""
    redis = fakeredis.FakeAsyncRedis()
    posts_core_app = build_posts_core_app(db_session, redis, tmp_path)
    feed_svc_app = build_feed_svc_app(posts_core_app, redis)
    gateway_app = build_gateway_app(posts_core_app, feed_svc_app, redis)

    yield {
        "redis": redis,
        "posts_core": posts_core_app,
        "feed_svc": feed_svc_app,
        "gateway": gateway_app,
    }


def make_gateway_client(gateway_app: FastAPI) -> httpx.AsyncClient:
    """A fresh client (its own cookie jar) against the gateway -- the
    *only* entrypoint this test ever calls directly; posts-core and
    feed-svc are reached exclusively through it, exactly as a real client
    of the split would."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway_app), base_url="http://gateway"
    )


async def _signup_and_login(gateway: httpx.AsyncClient, username: str) -> int:
    r = await gateway.post("/auth/signup", json={"username": username, "password": "secret123"})
    assert r.status_code == 201
    user_id = r.json()["id"]

    r = await gateway.post("/auth/login", json={"username": username, "password": "secret123"})
    assert r.status_code == 200

    return user_id


async def _drain_feed_worker_once(redis: fakeredis.FakeAsyncRedis) -> int:
    """One pass of `run_feed_worker`'s loop body (see worker.py): read
    whatever is new on `timeline:writes` for this consumer group, apply
    + ack each. A test stand-in for the long-running worker process the
    compose profile's `feed-worker` service runs forever."""
    await ensure_group(redis, TIMELINE_WRITES_STREAM, TIMELINE_WRITES_GROUP)
    messages = await read_group(
        redis, TIMELINE_WRITES_STREAM, TIMELINE_WRITES_GROUP, "test-feed-worker"
    )
    for message_id, payload in messages:
        await apply_timeline_write(redis, payload, max_len=800)
        await ack(redis, TIMELINE_WRITES_STREAM, TIMELINE_WRITES_GROUP, message_id)
    return len(messages)


async def test_post_reaches_followers_feed_across_the_split(split_apps, db_session):
    redis = split_apps["redis"]
    gateway_app = split_apps["gateway"]

    # Two separate clients -- two separate cookie jars -- against the same
    # gateway app, so U's and A's `echo_session` cookies never collide.
    uid = uuid.uuid4().hex[:8]
    async with make_gateway_client(gateway_app) as u_client, make_gateway_client(
        gateway_app
    ) as a_client:
        u_id = await _signup_and_login(u_client, f"u_{uid}")
        a_id = await _signup_and_login(a_client, f"a_{uid}")

        # U follows A, through the gateway -> posts-core.
        r = await u_client.post(f"/users/{a_id}/follow")
        assert r.status_code == 204

        # A posts, through the gateway -> posts-core. fanout_enabled=True
        # (set in build_posts_core_app) means this write also lands an
        # Outbox row in the SAME Postgres transaction as the post itself.
        r = await a_client.post("/posts", data={"body": "hello from A"})
        assert r.status_code == 201
        post_id = r.json()["id"]

        # The saga has not run yet. posts-core's Postgres now has the post
        # (and an unsent Outbox row) committed; feed-svc's Redis timeline
        # for U has nothing. These are two different services talking to
        # two different stores with no shared transaction -- there was
        # never a moment where both could be written atomically -- so
        # U's feed, read through the gateway -> feed-svc, is empty.
        r = await u_client.get("/feed")
        assert r.status_code == 200
        assert r.json() == []

        # Run the saga by hand: the producer (posts-core's relay) resolves
        # A's current followers and emits one already-addressed
        # {user_id, post_id} event per follower onto `timeline:writes`...
        relayed = await relay_fanout(db_session, redis)
        assert relayed == 1

        # ...then the consumer (feed-svc's worker) applies it to U's
        # Redis-backed timeline. Graph-free: it never touched Follow,
        # echo.models, or Postgres to do this.
        applied = await _drain_feed_worker_once(redis)
        assert applied == 1

        # Now U's feed, read through the SAME gateway route as before,
        # finally sees A's post -- hydrated (full body, not just an id)
        # by feed-svc calling posts-core's internal batch endpoint over
        # HTTP, the only contract the two services share.
        r = await u_client.get("/feed")
        assert r.status_code == 200
        feed = r.json()
        assert len(feed) == 1
        assert feed[0]["id"] == post_id
        assert feed[0]["author_id"] == a_id
        assert feed[0]["body"] == "hello from A"
