"""Stage-04c task 3: a dead-letter queue for poison messages.

Task 2 made delivery at-least-once: a handler that raises leaves its
message pending, unacked, for claim_stale to hand back out later. That is
correct for a transient failure, but a message whose handler *always*
raises (a poison message -- e.g. a payload the handler can never parse)
would be retried forever, and -- because claim_stale and read_group share
the same consumer group's PEL -- sit at the front of it blocking every
later message from ever being reclaimed behind it.

These tests pin the fix: after `max_attempts` failed deliveries, the
message is moved to a dead-letter stream (XADD of the payload plus a
failure reason) and XACKed off the main stream, so it stops being retried
and stops blocking. A good message enqueued after a poison one must still
be processed -- the fresh-read (">") path is independent of the PEL a
stuck poison message occupies.
"""

import json
from contextlib import asynccontextmanager

import fakeredis
import pytest_asyncio

from echo.models import Follow, Post, User
from echo.queue import (
    FANOUT_GROUP,
    FANOUT_STREAM,
    claim_stale,
    enqueue,
    ensure_group,
    read_group,
)
from echo.timeline import read_timeline
from echo.worker import _handle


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
async def redis():
    client = fakeredis.FakeAsyncRedis()
    try:
        yield client
    finally:
        await client.aclose()


async def test_poison_message_goes_to_dlq_after_max_attempts(db_session, redis):
    """A message whose handler always raises (missing `author_id` makes
    process_fanout_job raise KeyError no matter how many times it's
    retried) must stop being retried after `max_attempts` failed
    deliveries: moved to the dead-letter stream, and acked off the main
    stream's PEL."""
    author = await _make_user(db_session, "author_poison")
    post = await _make_post(db_session, author, "poison")

    @asynccontextmanager
    async def db_session_factory():
        yield db_session

    await ensure_group(redis, FANOUT_STREAM, FANOUT_GROUP)
    await enqueue(redis, FANOUT_STREAM, {"post_id": post.id})

    max_attempts = 2

    # Delivery 1 (fresh read): fails, stays pending -- under the threshold.
    [(message_id, payload)] = await read_group(
        redis, FANOUT_STREAM, FANOUT_GROUP, "worker-a", count=10, block_ms=1
    )
    await _handle(
        db_session_factory, redis, message_id, payload, max_len=800,
        max_attempts=max_attempts,
    )
    pending = await redis.xpending(FANOUT_STREAM, FANOUT_GROUP)
    assert pending["pending"] == 1

    # Delivery 2 (claim_stale bumps delivery count to 2 == max_attempts):
    # still fails, still under/at the threshold -- stays pending, not
    # dead-lettered yet.
    [(message_id, payload)] = await claim_stale(
        redis, FANOUT_STREAM, FANOUT_GROUP, "worker-b", min_idle_ms=0, count=10
    )
    await _handle(
        db_session_factory, redis, message_id, payload, max_len=800,
        max_attempts=max_attempts,
    )
    pending = await redis.xpending(FANOUT_STREAM, FANOUT_GROUP)
    assert pending["pending"] == 1

    # Delivery 3 (claim_stale bumps delivery count to 3 > max_attempts):
    # dead-lettered instead of handed to the handler again.
    [(message_id, payload)] = await claim_stale(
        redis, FANOUT_STREAM, FANOUT_GROUP, "worker-c", min_idle_ms=0, count=10
    )
    await _handle(
        db_session_factory, redis, message_id, payload, max_len=800,
        max_attempts=max_attempts,
    )

    # Off the main stream's PEL -- it will never be claimed or redelivered
    # again.
    pending = await redis.xpending(FANOUT_STREAM, FANOUT_GROUP)
    assert pending["pending"] == 0

    # ...and landed on the dead-letter stream with the original payload
    # plus a failure reason.
    dead_entries = await redis.xrange(f"{FANOUT_STREAM}:dead")
    assert len(dead_entries) == 1
    _dead_id, fields = dead_entries[0]
    assert json.loads(fields[b"data"]) == {"post_id": post.id}
    assert fields[b"reason"]


async def test_poison_message_does_not_block_following_messages(db_session, redis):
    """A good message enqueued after a poison one must still be
    processed: the fresh-read (">") path read_group uses is independent of
    the consumer group's PEL, where a still-retrying poison message sits
    -- only claim_stale ever looks there. No head-of-line blocking."""
    author = await _make_user(db_session, "author_hol")
    follower = await _make_user(db_session, "follower_hol")
    db_session.add(Follow(follower_id=follower.id, followee_id=author.id))
    await db_session.flush()
    poison_post = await _make_post(db_session, author, "poison")
    good_post = await _make_post(db_session, author, "good")

    @asynccontextmanager
    async def db_session_factory():
        yield db_session

    await ensure_group(redis, FANOUT_STREAM, FANOUT_GROUP)

    # Poison message: missing author_id, always raises. One failed
    # delivery leaves it pending/unacked, exactly like a real poison
    # message still "in flight" (not yet dead-lettered) would be.
    await enqueue(redis, FANOUT_STREAM, {"post_id": poison_post.id})
    [(poison_id, poison_payload)] = await read_group(
        redis, FANOUT_STREAM, FANOUT_GROUP, "worker-a", count=10, block_ms=1
    )
    await _handle(db_session_factory, redis, poison_id, poison_payload, max_len=800)

    # A good message enqueued afterward.
    await enqueue(
        redis, FANOUT_STREAM, {"post_id": good_post.id, "author_id": author.id}
    )

    # The fresh-read path must still deliver the good message immediately
    # -- it is not stuck behind the still-pending poison message.
    messages = await read_group(
        redis, FANOUT_STREAM, FANOUT_GROUP, "worker-b", count=10, block_ms=1
    )
    assert [m_payload for _mid, m_payload in messages] == [
        {"post_id": good_post.id, "author_id": author.id}
    ]

    for message_id, m_payload in messages:
        await _handle(db_session_factory, redis, message_id, m_payload, max_len=800)

    assert await read_timeline(redis, follower.id, limit=10) == [good_post.id]
