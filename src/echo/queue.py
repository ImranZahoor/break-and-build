"""A small job queue on top of Redis Streams (redis.asyncio), the same
client library and `redis_url` wiring sessions.py/cache.py already use.

Stage-04b (caching) removed slow reads from the request path; this stage
removes slow *writes* the same way: `POST /posts` enqueues a fanout job
instead of doing the fanout itself inline, and a separate worker process
(worker.py) does the actual work. `POST /posts` itself never calls
`enqueue` directly though -- see models.py's `Outbox` and worker.py's
`relay_outbox`: it writes the job into the outbox table in the same
transaction as the post, and the relay is what actually XADDs it onto
the stream, so the database write and the queue write can never drift
apart the way two independent operations could.

A Redis stream is an append-only log (`XADD`). A consumer group (`XGROUP
CREATE` / `XREADGROUP`) lets one or more workers share a stream without
duplicating work: each pending entry is delivered to exactly one consumer
in the group, and stays "pending" (undelivered-to-anyone-else, but not yet
forgotten) until that consumer `XACK`s it. A worker that crashes after
reading but before acking leaves the job claimable again instead of losing
it silently -- `claim_stale` (`XAUTOCLAIM`) is the recovery half of that:
it hands entries that have been pending longer than a min-idle-time back
out to a (possibly different) consumer, so a crashed or failed attempt
gets retried instead of sitting forgotten in the group's PEL forever.

`enqueue`/`read_group`/`ack`/`claim_stale` take a `redis.asyncio.Redis`
client explicitly rather than wrapping one in a class -- there is no
"queue disabled" variant to abstract over the way cache.py's `NoOpCache`
does: when fanout is off, no outbox row is ever written and worker.py's
relay never has anything to call `enqueue` with (see posts.py/worker.py).
"""

import json
from typing import Any

from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from echo.config import Settings

# The single stream fanout jobs are published to, and the consumer group
# worker.py's workers share to read them without duplicating work.
FANOUT_STREAM = "fanout:posts"
FANOUT_GROUP = "fanout-workers"


async def enqueue(client: Redis, stream: str, payload: dict[str, Any]) -> bytes:
    """XADD `payload` (JSON-encoded under a single field) onto `stream`.
    Returns the new entry's stream id."""
    return await client.xadd(stream, {"data": json.dumps(payload)})


async def ensure_group(client: Redis, stream: str, group: str) -> None:
    """Create `group` on `stream` if it doesn't exist yet. Idempotent: a
    second call (e.g. every worker on startup) is a no-op, not an error.
    `mkstream=True` so the group can be created before any producer has
    ever XADDed to the stream."""
    try:
        await client.xgroup_create(stream, group, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def _decode_fields(fields: dict) -> dict[str, Any]:
    data = fields.get("data")
    if data is None:
        data = fields[b"data"]
    if isinstance(data, bytes):
        data = data.decode()
    return json.loads(data)


async def read_group(
    client: Redis,
    stream: str,
    group: str,
    consumer: str,
    *,
    count: int = 10,
    block_ms: int = 1000,
) -> list[tuple[Any, dict[str, Any]]]:
    """XREADGROUP up to `count` new (never-delivered-to-this-group) entries
    for `consumer` in `group`, blocking up to `block_ms` if none are ready.
    Returns a list of (message_id, payload) pairs -- `message_id` is opaque
    and must be passed back to `ack` unchanged; `[]` on a timeout."""
    response = await client.xreadgroup(
        group, consumer, {stream: ">"}, count=count, block=block_ms
    )
    if not response:
        return []

    messages = []
    for _stream_name, entries in response:
        for message_id, fields in entries:
            messages.append((message_id, _decode_fields(fields)))
    return messages


async def ack(client: Redis, stream: str, group: str, message_id: Any) -> None:
    """XACK a processed entry so it isn't redelivered to the group."""
    await client.xack(stream, group, message_id)


async def claim_stale(
    client: Redis,
    stream: str,
    group: str,
    consumer: str,
    *,
    min_idle_ms: int,
    count: int = 10,
) -> list[tuple[Any, dict[str, Any]]]:
    """XAUTOCLAIM entries that have sat in the group's Pending Entries List
    -- delivered to some consumer, never acked -- for at least
    `min_idle_ms`, reassigning them to `consumer`. This is the redelivery
    path read_group alone can't provide: a worker that crashes (or whose
    handler raises) after XREADGROUP but before XACK leaves its message
    pending forever unless something claims it back. Returns
    (message_id, payload) pairs exactly like `read_group` -- call the same
    handler on them, then `ack` on success."""
    _cursor, entries, _deleted = await client.xautoclaim(
        stream, group, consumer, min_idle_time=min_idle_ms, start_id="0-0", count=count
    )
    return [(message_id, _decode_fields(fields)) for message_id, fields in entries]


async def get_delivery_count(
    client: Redis, stream: str, group: str, message_id: Any
) -> int:
    """How many times `message_id` has been delivered to a consumer in
    `group` -- 1 after its first XREADGROUP delivery, incremented again by
    every later XAUTOCLAIM reclaim. This is what lets `worker._handle`
    tell a merely-slow-to-succeed message apart from a poison one: a
    message whose handler always raises accumulates deliveries every time
    claim_stale reclaims it, while one that eventually succeeds gets acked
    (and leaves the PEL) long before that. 0 if the message isn't in the
    group's PEL at all (already acked, or never existed)."""
    entries = await client.xpending_range(
        stream, group, min=message_id, max=message_id, count=1
    )
    if not entries:
        return 0
    return entries[0]["times_delivered"]


def dead_letter_stream(stream: str) -> str:
    """The dead-letter stream a poison message from `stream` is moved to."""
    return f"{stream}:dead"


async def dead_letter(
    client: Redis,
    stream: str,
    group: str,
    message_id: Any,
    payload: dict[str, Any],
    reason: str,
) -> bytes:
    """Move a poison message off `stream` for good: XADD `payload` plus
    `reason` onto `dead_letter_stream(stream)`, then XACK `message_id` off
    `stream`/`group` so it stops being redelivered. Acking is what matters
    for head-of-line blocking: a message left pending in the PEL is what
    claim_stale keeps handing back out (and, since claim_stale reclaims in
    stream order, is what sits in front of every later message); acking it
    frees that spot for good. Returns the dead-letter stream's new entry
    id."""
    entry_id = await client.xadd(
        dead_letter_stream(stream),
        {"data": json.dumps(payload), "reason": reason},
    )
    await client.xack(stream, group, message_id)
    return entry_id


def make_fanout_redis(settings: Settings) -> Redis | None:
    """Build the fanout redis client, or None when fanout is off.

    Mirrors make_cache/make_session_store's "off by default" shape: with
    `fanout_enabled=False` this never even opens a connection, so a
    fanout-less app (the default) is unaffected by Redis being unreachable.
    """
    if not settings.fanout_enabled:
        return None
    return Redis.from_url(settings.redis_url)


def get_fanout_redis(request: Request) -> Redis | None:
    return request.app.state.fanout_redis
