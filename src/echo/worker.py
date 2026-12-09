"""The fanout worker: consumes `queue.FANOUT_STREAM` and applies the
timeline writes fan-out-on-write needs.

`process_fanout_job` is the handler, factored out from the consume loop so
tests can call it directly on one job instead of needing a live worker
process (see tests/test_fanout.py). `run_worker` is the actual entrypoint
-- `python -m echo.worker` -- that loops `queue.claim_stale` (retrying
jobs abandoned by a crashed or failed previous attempt) and
`queue.read_group` (reading new jobs), calling the handler on each and
acking only on success -- see `_handle` and tests/test_queue.py for the
at-least-once/idempotent behavior that gives. `_handle` also bounds that
retry loop: a message delivered more than `fanout_max_attempts` times
(a poison message -- one whose handler will never succeed) is dead-lettered
(`queue.dead_letter`) instead of retried again, so it stops occupying the
front of the group's PEL and blocking later messages -- see
tests/test_dlq.py.

`run_worker` also relays the transactional outbox (`relay_outbox`) every
pass, before claiming/reading: `posts.py`'s create_post writes a fanout
event into the `outbox` table in the same transaction as the post instead
of enqueueing to Redis directly, so the two can never drift (one
committed, the other not) the way two separate operations could --
`relay_outbox` is what actually gets those rows onto the stream, publishing
each unsent row and marking it sent. See tests/test_outbox.py.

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
from datetime import UTC, datetime

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from echo import db as db_module
from echo.config import Settings, get_settings
from echo.models import Follow, Outbox
from echo.queue import (
    FANOUT_GROUP,
    FANOUT_STREAM,
    ack,
    claim_stale,
    dead_letter,
    enqueue,
    ensure_group,
    get_delivery_count,
    read_group,
)
from echo.timeline import add_to_timeline

logger = logging.getLogger(__name__)


async def process_fanout_job(
    db: AsyncSession, redis: Redis, payload: dict, max_len: int
) -> None:
    """Fan `payload["post_id"]` (authored by `payload["author_id"]`) out to
    every current follower's precomputed timeline. See module docstring for
    why this is current followers only, not a historical backfill.

    Idempotent: `add_to_timeline`'s `ZADD` of the same (follower, post_id)
    pair is a no-op on a repeat call (same member, same score), and nothing
    else here has a side effect. So re-running this on a message that was
    redelivered after a crash or a failed attempt -- `run_worker`'s
    at-least-once delivery guarantees exactly that can happen -- leaves
    every follower's timeline exactly as if it had only run once."""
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


async def relay_outbox(db: AsyncSession, redis: Redis, batch_size: int = 100) -> int:
    """The outbox relay (see models.py's Outbox, posts.py's create_post):
    publish every unsent (`sent_at IS NULL`) outbox row to its `topic`
    stream via `queue.enqueue`, oldest first, then mark it sent. Returns
    how many rows were relayed.

    Publishes *then* marks sent, not the other way around: if this
    process dies between the XADD and the `sent_at` update, the row is
    still unsent and a later pass republishes it -- a harmless duplicate,
    since the fanout consumer (`process_fanout_job`) is already
    idempotent to redelivery. Marking sent first and crashing before the
    publish would instead lose the event outright, which is exactly what
    the outbox exists to prevent. So this gives each row *at least once*
    delivery to the stream, not exactly once -- and in a normal run
    (no crash mid-row), each unsent row is published exactly once and
    never picked up again, since the next pass's query excludes it."""
    result = await db.execute(
        select(Outbox).where(Outbox.sent_at.is_(None)).order_by(Outbox.id).limit(batch_size)
    )
    rows = result.scalars().all()
    for row in rows:
        await enqueue(redis, row.topic, row.payload)
        row.sent_at = datetime.now(UTC).replace(tzinfo=None)
        await db.commit()
    return len(rows)


async def _handle(
    db_session_factory,
    redis: Redis,
    message_id,
    payload: dict,
    max_len: int,
    max_attempts: int = 5,
) -> None:
    """Run one job's handler and ack it -- but only on success. A message
    is acked after `process_fanout_job` returns normally; if it raises,
    the message is left exactly where it was (pending, unacked) for
    `claim_stale` to hand back out on a later pass. This is what makes
    delivery at-least-once instead of at-most-once: a failed or crashed
    attempt never loses the job, it just leaves it for a retry.

    That retry loop needs a floor: a poison message -- one whose handler
    will never succeed -- would otherwise be retried forever, and (since
    claim_stale reclaims in stream order) sit at the head of the group's
    PEL blocking every later message from ever being reclaimed behind it.
    So before running the handler at all, check how many times this
    message has already been delivered (`get_delivery_count` -- counts
    this delivery too); once that exceeds `max_attempts`, dead-letter it
    (see `queue.dead_letter`) instead of giving it yet another attempt."""
    delivery_count = await get_delivery_count(redis, FANOUT_STREAM, FANOUT_GROUP, message_id)
    if delivery_count > max_attempts:
        logger.error(
            "fanout job exceeded max_attempts=%d (delivered %d times), "
            "dead-lettering, payload=%r",
            max_attempts, delivery_count, payload,
        )
        await dead_letter(
            redis, FANOUT_STREAM, FANOUT_GROUP, message_id, payload,
            reason=f"exceeded max_attempts={max_attempts}",
        )
        return

    async with db_session_factory() as db:
        try:
            await process_fanout_job(db, redis, payload, max_len)
        except Exception:
            logger.exception("fanout job failed, payload=%r", payload)
            return
    await ack(redis, FANOUT_STREAM, FANOUT_GROUP, message_id)


async def run_worker(settings: Settings | None = None) -> None:
    """The long-running consume loop: `python -m echo.worker`'s entrypoint.
    Each pass does three things: `relay_outbox` first, publishing any
    outbox rows posts.py's create_post wrote in the same transaction as a
    post but hasn't yet reached the stream (see relay_outbox's docstring);
    then `claim_stale` reclaims any job that has sat unacked in the
    group's PEL for longer than `fanout_claim_idle_ms` -- the previous
    attempt's consumer crashed, or its handler raised -- and hands it to
    this consumer for a retry; `read_group` then reads any never-delivered
    jobs (including ones the relay pass just published). All three run
    every pass, forever, until cancelled."""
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
            async with db_module.async_session_factory() as db:
                await relay_outbox(db, redis)

            reclaimed = await claim_stale(
                redis,
                FANOUT_STREAM,
                FANOUT_GROUP,
                consumer_name,
                min_idle_ms=settings.fanout_claim_idle_ms,
                count=10,
            )
            for message_id, payload in reclaimed:
                await _handle(
                    db_module.async_session_factory, redis, message_id, payload,
                    settings.timeline_max_len, settings.fanout_max_attempts,
                )

            messages = await read_group(
                redis, FANOUT_STREAM, FANOUT_GROUP, consumer_name, count=10, block_ms=1000
            )
            for message_id, payload in messages:
                await _handle(
                    db_module.async_session_factory, redis, message_id, payload,
                    settings.timeline_max_len, settings.fanout_max_attempts,
                )
    finally:
        await redis.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
