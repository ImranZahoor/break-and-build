"""A small job queue on top of Redis Streams (redis.asyncio), the same
client library and `redis_url` wiring sessions.py/cache.py already use.

Stage-04b (caching) removed slow reads from the request path; this stage
removes slow *writes* the same way: `POST /posts` enqueues a fanout job
instead of doing the fanout itself inline, and a separate worker process
(worker.py) does the actual work.

A Redis stream is an append-only log (`XADD`). A consumer group (`XGROUP
CREATE` / `XREADGROUP`) lets one or more workers share a stream without
duplicating work: each pending entry is delivered to exactly one consumer
in the group, and stays "pending" (undelivered-to-anyone-else, but not yet
forgotten) until that consumer `XACK`s it. A worker that crashes after
reading but before acking leaves the job claimable again instead of losing
it silently -- recovering abandoned pending entries (`XCLAIM`/`XAUTOCLAIM`)
is the natural next step but is out of scope here; this module only adds
the read-then-ack shape the brief asks for.

`enqueue`/`read_group`/`ack` take a `redis.asyncio.Redis` client explicitly
rather than wrapping one in a class -- there is no "queue disabled" variant
to abstract over the way cache.py's `NoOpCache` does: when fanout is off,
callers simply never reach these functions at all (see posts.py/worker.py).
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
