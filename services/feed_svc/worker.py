"""feed-svc's consumer side of the `timeline:writes` saga.

The producer (posts_core.relay.relay_fanout) has already resolved "which
users get this post" on posts-core's side, where the social graph lives
-- see its module docstring. All that's left for feed-worker to do with
each `{"user_id", "post_id"}` event is apply it to that one user's
Redis-backed timeline (echo.timeline.add_to_timeline). That is why this
module imports only echo.timeline and echo.queue (plus services.common
for the stream/group names) -- never echo.models/echo.db/Follow: feed-svc
must never touch Postgres or the social graph (see services/feed_svc/
app.py's module docstring), and this worker is no exception.
"""

import asyncio
import logging
import os
import socket

from redis.asyncio import Redis

from echo.queue import ack, ensure_group, read_group
from echo.timeline import add_to_timeline

from services.common import TIMELINE_WRITES_GROUP, TIMELINE_WRITES_STREAM
from services.feed_svc.config import REDIS_URL

logger = logging.getLogger(__name__)


async def apply_timeline_write(redis: Redis, payload: dict, max_len: int) -> None:
    """Apply one `{"user_id", "post_id"}` event to that user's timeline.
    The post id is both member and score -- see timeline.py's module
    docstring for why. `add_to_timeline`'s ZADD of the same (user, post_id)
    pair is a no-op on a repeat call, so this is idempotent by
    construction: redelivery of the same event (at-least-once, like 4c's
    fanout) leaves the timeline exactly as if it had only run once."""
    await add_to_timeline(redis, payload["user_id"], payload["post_id"], payload["post_id"], max_len)


async def run_feed_worker() -> None:
    """The long-running consume loop: `python -m services.feed_svc.worker`.
    Each pass reads new `timeline:writes` events for this consumer and
    applies + acks each one on success, mirroring echo.worker.run_worker's
    read_group/ack shape (minus claim_stale/dead-lettering, out of scope
    for this task)."""
    max_len = int(os.environ.get("TIMELINE_MAX_LEN", "800"))
    redis = Redis.from_url(REDIS_URL)
    consumer_name = f"feed-worker-{socket.gethostname()}-{os.getpid()}"

    await ensure_group(redis, TIMELINE_WRITES_STREAM, TIMELINE_WRITES_GROUP)
    logger.info("feed-worker started, consumer=%s", consumer_name)

    try:
        while True:
            messages = await read_group(
                redis,
                TIMELINE_WRITES_STREAM,
                TIMELINE_WRITES_GROUP,
                consumer_name,
                count=10,
                block_ms=1000,
            )
            for message_id, payload in messages:
                try:
                    await apply_timeline_write(redis, payload, max_len)
                except Exception:
                    logger.exception("timeline write failed, payload=%r", payload)
                    continue
                await ack(redis, TIMELINE_WRITES_STREAM, TIMELINE_WRITES_GROUP, message_id)
    finally:
        await redis.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_feed_worker())


if __name__ == "__main__":
    main()
