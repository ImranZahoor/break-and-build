"""posts-core's producer-side relay for the `timeline:writes` saga.

4c's `echo.worker.relay_outbox` publishes each unsent Outbox row verbatim
onto `queue.FANOUT_STREAM`, and the 4c fanout worker resolves the
author's followers itself when it later consumes that event. The split
moves recipient resolution to the producer side instead: `relay_fanout`
reads the same unsent-Outbox rows, but -- because posts-core is the one
service that still owns the social graph (`Follow`) -- it resolves the
author's *current* followers right here, and enqueues one
already-addressed `{"user_id", "post_id"}` event per follower onto a
brand new stream, `services.common.TIMELINE_WRITES_STREAM`. That is what
lets the consumer on the other side of the split (feed-worker) stay
graph-free: by the time an event reaches it, "who" has already been
decided, so it never needs Follow, echo.models, or echo.db.

This is a parallel, separate path from 4c's: `FANOUT_STREAM`/
`FANOUT_GROUP`, `process_fanout_job`, and `relay_outbox` in
src/echo/worker.py and src/echo/queue.py are untouched by this module --
their tests still exercise the monolith's original fanout end to end.
`relay_fanout` happens to read the exact same Outbox table (and, like
`relay_outbox`, the exact same follower query `process_fanout_job` uses),
but publishes to a different stream, so the two relays can run side by
side without colliding on it. (A single Outbox row read by both relays
would be fanned out twice -- an accepted duplicate during a transition,
not something this task needs to solve.)
"""

import asyncio
import logging
from datetime import UTC, datetime

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from echo import db as db_module
from echo.config import get_settings
from echo.models import Follow, Outbox
from echo.queue import enqueue

from services.common import TIMELINE_WRITES_STREAM

logger = logging.getLogger(__name__)


async def relay_fanout(db: AsyncSession, redis: Redis, batch_size: int = 100) -> int:
    """Publish-then-mark, same at-least-once discipline as 4c's
    `relay_outbox` (see its docstring): for each unsent Outbox row,
    oldest first, resolve the post's author's current followers, enqueue
    one `{"user_id": follower_id, "post_id": post_id}` event per follower
    onto `TIMELINE_WRITES_STREAM`, and only then mark the row sent. If
    this process dies mid-row, the row is still unsent and a later pass
    republishes all of its events -- a harmless duplicate, since
    feed-worker's `apply_timeline_write` is idempotent to redelivery.

    A post with zero followers still gets its row marked sent (zero
    events is a valid outcome, not a reason to leave the row unprocessed
    forever). Returns how many outbox rows were relayed."""
    result = await db.execute(
        select(Outbox).where(Outbox.sent_at.is_(None)).order_by(Outbox.id).limit(batch_size)
    )
    rows = result.scalars().all()

    for row in rows:
        post_id = row.payload["post_id"]
        author_id = row.payload["author_id"]

        follower_result = await db.execute(
            select(Follow.follower_id).where(Follow.followee_id == author_id)
        )
        follower_ids = follower_result.scalars().all()

        for follower_id in follower_ids:
            await enqueue(
                redis, TIMELINE_WRITES_STREAM, {"user_id": follower_id, "post_id": post_id}
            )

        row.sent_at = datetime.now(UTC).replace(tzinfo=None)
        await db.commit()

    return len(rows)


async def run_relay() -> None:
    """The long-running relay loop: `python -m services.posts_core.relay`.
    Mirrors `echo.worker.run_worker`'s shape, but relay-only -- there is
    no consume loop here, that's feed-worker's job on the other side of
    the split."""
    settings = get_settings()
    redis = Redis.from_url(settings.redis_url)
    logger.info("posts-core relay started")

    try:
        while True:
            async with db_module.async_session_factory() as db:
                relayed = await relay_fanout(db, redis)
                if relayed:
                    logger.info("relayed %d outbox row(s)", relayed)
            await asyncio.sleep(1)
    finally:
        await redis.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_relay())


if __name__ == "__main__":
    main()
