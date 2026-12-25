"""Stage-04c task 4: a transactional outbox for fanout events.

The dual-write problem: `POST /posts` writing the post to Postgres and
enqueueing a fanout job to Redis are two separate operations. If the
process dies between them, the post exists with no fanout job ever
enqueued (or, with a different ordering, a job referencing a post that
never actually committed). The fix is the classic transactional outbox:
write the fanout event into an `outbox` table in the *same* transaction as
the post (so they commit or roll back together -- see
test_post_and_outbox_commit_together and
test_rolled_back_post_leaves_no_outbox_row), and have a separate relay
(worker.relay_outbox) publish unsent outbox rows to the real stream and
mark them sent (test_relay_publishes_unsent_outbox_rows_once).

Uses the real test Postgres (via conftest's db_session) for the
transaction tests, and fakeredis for the stream, the same way
test_fanout.py/test_queue.py/test_dlq.py do.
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
from echo.models import Outbox, Post, User
from echo.queue import FANOUT_STREAM, get_fanout_redis
from echo.sessions import get_user_aware_read_session
from echo.worker import relay_outbox

settings = get_settings()


@pytest_asyncio.fixture
async def fanout_client(db_session, tmp_path):
    """Like test_fanout.py's fixture: fanout_enabled=True, app.state's
    fanout redis client pointed at fakeredis."""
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


async def test_post_and_outbox_commit_together(as_fanout_user, db_session):
    """Creating a post with fanout enabled writes an outbox row in the
    same transaction as the post: both are visible once the request's
    commit has gone through."""
    client, _app = as_fanout_user

    r = await client.post("/posts", data={"body": "hello outbox"})
    assert r.status_code == 201
    post_id = r.json()["id"]

    post = await db_session.get(Post, post_id)
    assert post is not None

    result = await db_session.execute(select(Outbox))
    rows = result.scalars().all()
    assert len(rows) == 1
    assert rows[0].topic == FANOUT_STREAM
    assert rows[0].payload["post_id"] == post_id
    assert rows[0].sent_at is None


async def test_rolled_back_post_leaves_no_outbox_row(db_session):
    """If the transaction that would insert the post and its outbox row
    never commits (an error before commit -- simulated here by rolling
    back explicitly instead of committing), neither the post nor the
    outbox event persists. The outbox doesn't just avoid a missing event;
    it avoids a *drifted* one, because it can never commit without the
    post it describes also having committed."""
    user = User(username="author_rollback", password_hash="hash")
    db_session.add(user)
    await db_session.flush()

    post = Post(author_id=user.id, body="will roll back")
    db_session.add(post)
    await db_session.flush()
    post_id = post.id

    db_session.add(
        Outbox(topic=FANOUT_STREAM, payload={"post_id": post_id, "author_id": user.id})
    )
    await db_session.flush()

    # Simulates a failure before commit: roll back instead of committing.
    await db_session.rollback()

    assert await db_session.get(Post, post_id) is None
    result = await db_session.execute(select(Outbox))
    assert result.scalars().all() == []


async def test_relay_publishes_unsent_outbox_rows_once(db_session):
    """The relay publishes an unsent outbox row to its stream and marks it
    sent -- and a later pass does not re-publish a row already marked
    sent."""
    user = User(username="author_relay", password_hash="hash")
    db_session.add(user)
    await db_session.flush()

    post = Post(author_id=user.id, body="relay me")
    db_session.add(post)
    await db_session.flush()

    outbox_row = Outbox(
        topic=FANOUT_STREAM, payload={"post_id": post.id, "author_id": user.id}
    )
    db_session.add(outbox_row)
    await db_session.commit()

    redis = fakeredis.FakeAsyncRedis()

    relayed = await relay_outbox(db_session, redis)
    assert relayed == 1

    entries = await redis.xrange(FANOUT_STREAM)
    assert len(entries) == 1

    await db_session.refresh(outbox_row)
    assert outbox_row.sent_at is not None

    # Second pass: the row is already sent, so it must not be published
    # again.
    relayed_again = await relay_outbox(db_session, redis)
    assert relayed_again == 0

    entries = await redis.xrange(FANOUT_STREAM)
    assert len(entries) == 1
