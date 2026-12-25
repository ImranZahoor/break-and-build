"""Stage-04c task 2: at-least-once delivery + idempotent application.

Task 1 left two gaps the module docstrings in queue.py/worker.py already
call out: (1) a job whose handler raises is never acked (correct -- it must
stay redeliverable) but nothing ever reclaims it from the group's Pending
Entries List, so it is orphaned forever instead of actually being retried;
(2) nothing pins that re-applying the same fanout message twice is a no-op.
These tests pin both, at the queue/worker function level (not through the
HTTP layer -- see test_fanout.py for that), using fakeredis the same way
test_fanout.py does.
"""

from contextlib import asynccontextmanager

import fakeredis
import pytest_asyncio

from echo.models import Follow, Post, User
from echo.queue import (
    FANOUT_GROUP,
    FANOUT_STREAM,
    ack,
    claim_stale,
    enqueue,
    ensure_group,
    read_group,
)
from echo.timeline import read_timeline
from echo.worker import _handle, process_fanout_job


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


async def test_reprocessing_same_message_is_idempotent(db_session, redis):
    """Applying the same fanout payload twice (e.g. because the worker
    crashed after processing but before acking, and the message was later
    redelivered) must leave the follower's timeline identical: the same
    one member, not two."""
    author = await _make_user(db_session, "author_idem")
    follower = await _make_user(db_session, "follower_idem")
    db_session.add(Follow(follower_id=follower.id, followee_id=author.id))
    await db_session.flush()
    post = await _make_post(db_session, author, "hello once")

    payload = {"post_id": post.id, "author_id": author.id}

    await process_fanout_job(db_session, redis, payload, max_len=800)
    await process_fanout_job(db_session, redis, payload, max_len=800)

    assert await read_timeline(redis, follower.id, limit=10) == [post.id]
    assert await redis.zcard(f"timeline:{follower.id}") == 1


async def test_message_redelivered_until_acked():
    """A message read by a consumer but never acked (simulating a handler
    that raised, or a worker that crashed before acking) must stay
    reprocessable: claim_stale, run after the message has been idle past
    min_idle_ms, must hand it back out so a retry can happen -- it must not
    sit forgotten in the PEL forever."""
    redis = fakeredis.FakeAsyncRedis()
    try:
        await ensure_group(redis, FANOUT_STREAM, FANOUT_GROUP)
        await enqueue(redis, FANOUT_STREAM, {"post_id": 1, "author_id": 2})

        # First consumer reads it ("the handler fails") but never acks.
        # block_ms=1, not 0: BLOCK 0 means "block forever" in Redis's
        # stream semantics, which would hang this test the moment nothing
        # new is waiting.
        first_pass = await read_group(
            redis, FANOUT_STREAM, FANOUT_GROUP, "worker-a", count=10, block_ms=1
        )
        assert len(first_pass) == 1
        failed_message_id, failed_payload = first_pass[0]

        # Not acked yet: a second read with a fresh consumer sees nothing
        # new (it is pending to worker-a, not unclaimed).
        second_read = await read_group(
            redis, FANOUT_STREAM, FANOUT_GROUP, "worker-b", count=10, block_ms=1
        )
        assert second_read == []

        # The reclaim path: once the message has been idle long enough,
        # claim_stale hands it to a new consumer for a retry.
        reclaimed = await claim_stale(
            redis, FANOUT_STREAM, FANOUT_GROUP, "worker-b", min_idle_ms=0, count=10
        )
        assert len(reclaimed) == 1
        reclaimed_message_id, reclaimed_payload = reclaimed[0]
        assert reclaimed_message_id == failed_message_id
        assert reclaimed_payload == failed_payload

        # This time the retry "succeeds" and acks -- the message is gone
        # from the PEL for good.
        await ack(redis, FANOUT_STREAM, FANOUT_GROUP, reclaimed_message_id)
        pending = await redis.xpending(FANOUT_STREAM, FANOUT_GROUP)
        assert pending["pending"] == 0
    finally:
        await redis.aclose()


async def test_failed_job_is_retried_via_claim_not_abandoned(db_session, redis):
    """End-to-end through `worker._handle` (the function `run_worker`'s
    loop actually calls): a handler that raises leaves its message
    pending, not acked and not dropped. A later `claim_stale` pass hands
    that same message back out, and this time the handler succeeds --
    exercising the exact ack-after-success-only shape the bug report
    flagged (a failed job must be redeliverable, not orphaned)."""
    author = await _make_user(db_session, "author_retry")
    follower = await _make_user(db_session, "follower_retry")
    db_session.add(Follow(follower_id=follower.id, followee_id=author.id))
    await db_session.flush()
    post = await _make_post(db_session, author, "retry me")

    @asynccontextmanager
    async def db_session_factory():
        yield db_session

    await ensure_group(redis, FANOUT_STREAM, FANOUT_GROUP)
    # Missing "author_id" makes process_fanout_job raise a KeyError --
    # standing in for "the handler failed" (a crash works the same way:
    # _handle never reaches its `ack` call either way).
    await enqueue(redis, FANOUT_STREAM, {"post_id": post.id})
    [(message_id, bad_payload)] = await read_group(
        redis, FANOUT_STREAM, FANOUT_GROUP, "worker-a", count=10, block_ms=1
    )

    await _handle(db_session_factory, redis, message_id, bad_payload, max_len=800)

    # Not acked: the message is still sitting in the PEL, not dropped.
    pending = await redis.xpending(FANOUT_STREAM, FANOUT_GROUP)
    assert pending["pending"] == 1
    assert await read_timeline(redis, follower.id, limit=10) == []

    # claim_stale reclaims it for a retry, this time with a payload the
    # handler can actually process -- the retry succeeds and acks.
    reclaimed = await claim_stale(
        redis, FANOUT_STREAM, FANOUT_GROUP, "worker-b", min_idle_ms=0, count=10
    )
    assert len(reclaimed) == 1
    reclaimed_message_id, _ = reclaimed[0]
    good_payload = {"post_id": post.id, "author_id": author.id}

    await _handle(
        db_session_factory, redis, reclaimed_message_id, good_payload, max_len=800
    )

    pending = await redis.xpending(FANOUT_STREAM, FANOUT_GROUP)
    assert pending["pending"] == 0
    assert await read_timeline(redis, follower.id, limit=10) == [post.id]
