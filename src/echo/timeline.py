"""Per-user precomputed timelines: fan-out-on-write's read side.

The feed has been fan-out-on-read since stage 01 (social.py's `get_feed`
joins the follow graph against posts at request time). Fan-out-on-write
flips that: instead of computing "which posts does this user's feed show"
at read time, the worker (worker.py) computes it once per post, at write
time, and stores the answer -- one Redis sorted set per user, holding the
post ids that user's feed should show.

A sorted set is the natural fit: `ZADD` with `score` ordering members, so
`read_timeline` can page newest-first with `ZREVRANGEBYSCORE` the same way
social.py's read-time query pages with `ORDER BY ... DESC` + a cursor.
`add_to_timeline` caps the set to `max_len` entries (`ZREMRANGEBYRANK`
trims the lowest-scored/oldest members) so one user's timeline can't grow
without bound -- it's a *recent* feed, not a full history.

The score used throughout is the post id itself, not `created_at`: post
ids are already monotonically increasing in insertion order (an
auto-increment primary key), so they sort identically to `created_at` but
without the float-conversion/precision headache of turning a timestamp
into a Redis score, and without ties between posts created in the same
instant (which `created_at` alone can have).
"""

from redis.asyncio import Redis


def timeline_key(user_id: int) -> str:
    return f"timeline:{user_id}"


async def add_to_timeline(
    client: Redis, user_id: int, post_id: int, score: float, max_len: int
) -> None:
    """Add `post_id` to `user_id`'s timeline at `score`, then trim the
    timeline down to its `max_len` highest-scored (most recent) members."""
    key = timeline_key(user_id)
    await client.zadd(key, {str(post_id): score})
    # Keep only the top `max_len` by score: trim everything below rank
    # -(max_len + 1) counting from the bottom (lowest score first).
    await client.zremrangebyrank(key, 0, -(max_len + 1))


async def read_timeline(
    client: Redis, user_id: int, limit: int, cursor: int | None = None
) -> list[int]:
    """Return up to `limit` post ids from `user_id`'s timeline, highest
    score (most recent) first. `cursor`, when given, is the smallest post
    id already seen by the caller -- only strictly-older (lower-scored)
    posts are returned, the same pagination shape social.py's read-time
    feed uses (`Post.id < cursor`)."""
    key = timeline_key(user_id)
    max_score: str | float = "+inf" if cursor is None else f"({cursor}"
    raw_ids = await client.zrevrangebyscore(key, max_score, "-inf", start=0, num=limit)
    return [int(raw_id) for raw_id in raw_ids]
