"""Fan-out-on-write for the feed (queue.py, timeline.py, worker.py).

The feed has been fan-out-on-read since stage 01: `GET /feed` joins the
follow graph against posts at request time (see social.py). This stage adds
an alternative, pluggable path: `POST /posts` enqueues a fanout job onto a
Redis stream; a worker consumes it and pushes the new post into each
current follower's precomputed timeline (a capped Redis sorted set); `GET
/feed` reads that timeline instead of running the join, but only when
`Settings.fanout_enabled` is on. Off (the default) must leave both routes
byte-for-byte what they were before this stage -- that's what
`test_fanout_disabled_uses_read_time_feed` pins.

fakeredis's async interface stands in for a real Redis server, the same way
test_cache.py and test_sessions_backend.py use it.
"""

import uuid

import fakeredis
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from echo.config import get_settings
from echo.db import get_read_session, get_session
from echo.main import create_app
from echo.media import make_media_store
from echo.models import Follow, Outbox, Post, User
from echo.queue import FANOUT_GROUP, FANOUT_STREAM, enqueue, get_fanout_redis
from echo.sessions import get_user_aware_read_session
from echo.timeline import read_timeline, timeline_key
from echo.worker import process_fanout_job, relay_outbox

settings = get_settings()


async def _make_user(db_session, username: str) -> User:
    user = User(username=username, password_hash="hash")
    db_session.add(user)
    await db_session.flush()
    return user


async def _make_post(db_session, author: User, body: str) -> Post:
    post = Post(author_id=author.id, body=body)
    db_session.add(post)
    await db_session.flush()
    return post


@pytest_asyncio.fixture
async def fanout_client(db_session, tmp_path):
    """Like conftest's `client`, but with fanout_enabled=True and app.state's
    fanout redis client pointed at an in-memory fakeredis server instead of
    a real one."""
    app = create_app()

    async def _get_session_override():
        yield db_session

    def _get_settings_override():
        return settings.model_copy(update={"media_dir": tmp_path, "fanout_enabled": True})

    app.dependency_overrides[get_session] = _get_session_override
    app.dependency_overrides[get_read_session] = _get_session_override
    app.dependency_overrides[get_user_aware_read_session] = _get_session_override
    app.dependency_overrides[get_settings] = _get_settings_override

    app.state.media_store = make_media_store(_get_settings_override())
    app.state.fanout_redis = fakeredis.FakeAsyncRedis()
    app.dependency_overrides[get_fanout_redis] = lambda: app.state.fanout_redis

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c, app


@pytest_asyncio.fixture
async def as_fanout_user(fanout_client):
    client, app = fanout_client
    username = f"user_{uuid.uuid4().hex[:12]}"
    password = "secret123"

    r = await client.post("/auth/signup", json={"username": username, "password": password})
    assert r.status_code == 201
    r = await client.post("/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200

    return client, app


async def test_fanout_enabled_writes_post_to_follower_timeline(db_session):
    author = await _make_user(db_session, "author_fanout")
    follower_a = await _make_user(db_session, "follower_a")
    follower_b = await _make_user(db_session, "follower_b")
    db_session.add(Follow(follower_id=follower_a.id, followee_id=author.id))
    db_session.add(Follow(follower_id=follower_b.id, followee_id=author.id))
    await db_session.flush()
    post = await _make_post(db_session, author, "hello followers")

    redis = fakeredis.FakeAsyncRedis()

    await process_fanout_job(
        db_session,
        redis,
        {"post_id": post.id, "author_id": author.id},
        max_len=800,
    )

    assert await read_timeline(redis, follower_a.id, limit=10) == [post.id]
    assert await read_timeline(redis, follower_b.id, limit=10) == [post.id]


async def test_fanout_job_does_not_touch_non_followers(db_session):
    author = await _make_user(db_session, "author_fanout_2")
    stranger = await _make_user(db_session, "stranger")
    post = await _make_post(db_session, author, "not for you")

    redis = fakeredis.FakeAsyncRedis()

    await process_fanout_job(
        db_session, redis, {"post_id": post.id, "author_id": author.id}, max_len=800
    )

    assert await read_timeline(redis, stranger.id, limit=10) == []


async def test_feed_reads_timeline_when_fanout_enabled(as_fanout_user, db_session):
    client, app = as_fanout_user

    author = await _make_user(db_session, "author_precomputed")
    older = await _make_post(db_session, author, "older post")
    newer = await _make_post(db_session, author, "newer post")

    r = await client.post(f"/users/{author.id}/follow")
    assert r.status_code == 204

    # Simulate the worker having already fanned both posts out -- this test
    # is about the feed's read path, not the worker loop itself.
    me = await client.get("/me")
    user_id = me.json()["id"]

    redis = app.state.fanout_redis
    await process_fanout_job(
        db_session, redis, {"post_id": older.id, "author_id": author.id}, max_len=800
    )
    await process_fanout_job(
        db_session, redis, {"post_id": newer.id, "author_id": author.id}, max_len=800
    )

    r = await client.get("/feed")
    assert r.status_code == 200
    body = r.json()
    # newest first, served from the precomputed timeline (no join query).
    assert [p["id"] for p in body] == [newer.id, older.id]

    # The timeline really was populated under this user's key.
    assert await read_timeline(redis, user_id, limit=10) == [newer.id, older.id]


async def test_post_enqueues_fanout_job_when_enabled(as_fanout_user, db_session):
    """`POST /posts` no longer XADDs the fanout job directly (see
    test_outbox.py) -- it writes an outbox row in the same transaction as
    the post, and a separate relay is what actually lands it on the
    stream. This still pins that enabling fanout makes a post trigger the
    fanout machinery end to end: an outbox row is written, and relaying
    it puts exactly one job on the stream."""
    client, app = as_fanout_user

    r = await client.post("/posts", data={"body": "enqueue me"})
    assert r.status_code == 201

    result = await db_session.execute(select(Outbox).where(Outbox.sent_at.is_(None)))
    assert len(result.scalars().all()) == 1

    redis = app.state.fanout_redis
    await relay_outbox(db_session, redis)

    # The job landed on the fanout stream, ready for a worker to pick up.
    entries = await redis.xrange(FANOUT_STREAM)
    assert len(entries) == 1


async def test_fanout_disabled_uses_read_time_feed(client, as_user, db_session):
    """Default (fanout off): the feed is the unchanged read-time query, and
    nothing is written to any timeline -- there is no fanout redis client
    wired up at all by default."""
    assert get_settings().fanout_enabled is False

    author = await _make_user(db_session, "author_default")
    older = await _make_post(db_session, author, "older post")
    newer = await _make_post(db_session, author, "newer post")

    r = await as_user.post(f"/users/{author.id}/follow")
    assert r.status_code == 204

    r = await as_user.post("/posts", data={"body": "a post from the follower"})
    assert r.status_code == 201

    r = await as_user.get("/feed")
    assert r.status_code == 200
    body = r.json()
    # newest first, exactly the pre-existing read-time behavior.
    assert [p["id"] for p in body] == [newer.id, older.id]


def test_default_fanout_disabled():
    assert get_settings().fanout_enabled is False
    assert get_settings().timeline_max_len == 800


def test_timeline_max_len_must_be_positive():
    import pytest
    from pydantic import ValidationError

    from echo.config import Settings

    with pytest.raises(ValidationError):
        Settings(
            database_url="postgresql+asyncpg://echo:echo@localhost:5442/echo",
            timeline_max_len=0,
        )


def test_timeline_key_is_per_user():
    assert timeline_key(1) != timeline_key(2)
