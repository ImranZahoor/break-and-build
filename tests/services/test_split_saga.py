"""Stage 05a task 3: the saga that replaces the 4c monolith worker's
single-process fanout with two independent processes split across the
posts-core/feed-svc boundary.

posts-core owns the social graph (Follow), so recipient resolution has
to live there -- `relay_fanout` reads the same unsent-Outbox rows 4c's
`relay_outbox` does, but instead of republishing the author/post event
as-is, it resolves the author's current followers right there and
enqueues one already-addressed `{user_id, post_id}` event per follower
onto a new stream (`timeline:writes`, services/common.py). That is what
lets feed-worker -- the consumer on the other side -- apply timeline
writes without ever importing echo.models/echo.db/Follow: by the time an
event reaches it, "who" has already been decided.

Real Postgres (via conftest's db_session) for the Follow/Outbox rows,
fakeredis for the stream and the timeline, mirroring test_outbox.py/
test_fanout.py's existing pattern.
"""

import fakeredis

from echo.models import Follow, Outbox, Post, User
from echo.queue import FANOUT_STREAM, enqueue, ensure_group, read_group
from echo.timeline import read_timeline
from services.common import TIMELINE_WRITES_GROUP, TIMELINE_WRITES_STREAM
from services.feed_svc.worker import apply_timeline_write
from services.posts_core.relay import relay_fanout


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


async def test_relay_fans_post_to_each_follower(db_session):
    author = await _make_user(db_session, "author_relay")
    f1 = await _make_user(db_session, "f1")
    f2 = await _make_user(db_session, "f2")
    f3 = await _make_user(db_session, "f3")
    db_session.add_all(
        [
            Follow(follower_id=f1.id, followee_id=author.id),
            Follow(follower_id=f2.id, followee_id=author.id),
            Follow(follower_id=f3.id, followee_id=author.id),
        ]
    )
    await db_session.flush()
    post = await _make_post(db_session, author, "hello followers")

    outbox_row = Outbox(
        topic=FANOUT_STREAM,
        payload={"post_id": post.id, "author_id": author.id},
    )
    db_session.add(outbox_row)
    await db_session.commit()

    redis = fakeredis.FakeAsyncRedis()

    relayed = await relay_fanout(db_session, redis)
    assert relayed == 1

    entries = await redis.xrange(TIMELINE_WRITES_STREAM)
    assert len(entries) == 3

    await db_session.refresh(outbox_row)
    assert outbox_row.sent_at is not None


async def test_relay_marks_sent_even_with_no_followers(db_session):
    author = await _make_user(db_session, "author_no_followers")
    post = await _make_post(db_session, author, "nobody follows me")

    outbox_row = Outbox(
        topic=FANOUT_STREAM,
        payload={"post_id": post.id, "author_id": author.id},
    )
    db_session.add(outbox_row)
    await db_session.commit()

    redis = fakeredis.FakeAsyncRedis()

    relayed = await relay_fanout(db_session, redis)
    assert relayed == 1

    entries = await redis.xrange(TIMELINE_WRITES_STREAM)
    assert entries == []

    await db_session.refresh(outbox_row)
    assert outbox_row.sent_at is not None


async def test_feed_worker_applies_writes():
    redis = fakeredis.FakeAsyncRedis()

    await enqueue(redis, TIMELINE_WRITES_STREAM, {"user_id": 1, "post_id": 100})
    await enqueue(redis, TIMELINE_WRITES_STREAM, {"user_id": 2, "post_id": 200})

    await ensure_group(redis, TIMELINE_WRITES_STREAM, TIMELINE_WRITES_GROUP)
    messages = await read_group(
        redis, TIMELINE_WRITES_STREAM, TIMELINE_WRITES_GROUP, "test-consumer"
    )
    assert len(messages) == 2

    for _message_id, payload in messages:
        await apply_timeline_write(redis, payload, max_len=800)

    assert await read_timeline(redis, 1, limit=10) == [100]
    assert await read_timeline(redis, 2, limit=10) == [200]


async def test_apply_is_idempotent():
    redis = fakeredis.FakeAsyncRedis()

    await apply_timeline_write(redis, {"user_id": 9, "post_id": 55}, max_len=800)
    await apply_timeline_write(redis, {"user_id": 9, "post_id": 55}, max_len=800)

    assert await read_timeline(redis, 9, limit=10) == [55]
