"""The fanout worker: consumes `queue.FANOUT_STREAM` and applies the
timeline writes fan-out-on-write needs.

`process_fanout_job` is the handler, factored out from the consume loop so
tests can call it directly on one job instead of needing a live worker
process (see tests/test_fanout.py). `run_worker` is the actual entrypoint
-- `python -m echo.worker` -- that loops `queue.read_group`, calls the
handler, and acks.

Fan-out is to the author's *current* followers only: `process_fanout_job`
looks up `Follow` at the moment the job is processed, not at the moment the
post was created. A user who follows the author *after* the post was
published will not see it backfilled into their timeline -- only fanout
for posts published after they followed. Backfilling a new follow's
timeline with the followee's existing posts is out of scope for this
stage (the brief calls this out explicitly); it would need its own job
(walk the new followee's recent posts and fan each into the new
follower's timeline) triggered from `follow_user` in social.py.
"""

import asyncio
import logging
import os
import socket

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from echo import db as db_module
from echo.config import Settings, get_settings
from echo.models import Follow
from echo.queue import FANOUT_GROUP, FANOUT_STREAM, ack, ensure_group, read_group
from echo.timeline import add_to_timeline

logger = logging.getLogger(__name__)


async def process_fanout_job(
    db: AsyncSession, redis: Redis, payload: dict, max_len: int
) -> None:
    """Fan `payload["post_id"]` (authored by `payload["author_id"]`) out to
    every current follower's precomputed timeline. See module docstring for
    why this is current followers only, not a historical backfill."""
    post_id = payload["post_id"]
    author_id = payload["author_id"]

    result = await db.execute(
        select(Follow.follower_id).where(Follow.followee_id == author_id)
    )
    follower_ids = result.scalars().all()

    # The post id itself is the score -- see timeline.py's module docstring
    # for why (monotonic, no float/tie headaches with created_at).
    for follower_id in follower_ids:
        await add_to_timeline(redis, follower_id, post_id, post_id, max_len)


async def run_worker(settings: Settings | None = None) -> None:
    """The long-running consume loop: `python -m echo.worker`'s entrypoint.
    Reads jobs off `FANOUT_STREAM` in `FANOUT_GROUP`, applies them, and acks
    -- forever, until cancelled."""
    settings = settings or get_settings()
    redis = Redis.from_url(settings.redis_url)
    # Distinct per process, so multiple worker containers (e.g. scaled
    # `docker compose up --scale worker=3`) register as distinct consumers
    # in the group instead of colliding.
    consumer_name = f"worker-{socket.gethostname()}-{os.getpid()}"

    await ensure_group(redis, FANOUT_STREAM, FANOUT_GROUP)
    logger.info("fanout worker started, consumer=%s", consumer_name)

    try:
        while True:
            messages = await read_group(
                redis, FANOUT_STREAM, FANOUT_GROUP, consumer_name, count=10, block_ms=1000
            )
            for message_id, payload in messages:
                async with db_module.async_session_factory() as db:
                    try:
                        await process_fanout_job(
                            db, redis, payload, settings.timeline_max_len
                        )
                    except Exception:
                        logger.exception("fanout job failed, payload=%r", payload)
                        continue
                await ack(redis, FANOUT_STREAM, FANOUT_GROUP, message_id)
    finally:
        await redis.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
