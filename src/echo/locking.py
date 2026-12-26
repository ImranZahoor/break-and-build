"""A standalone Redis distributed lock with a monotonic fencing token.

This is the 4d.4 teaching payload: distributed locks, fencing tokens, and
the "zombie write" problem a lock alone cannot fix. It is not wired into
drops_service.py or the claim router -- see config.py's drop_lock_enabled
comment for why: for a single transactional database, the row_lock/atomic
claim strategies (see drops_service.py) are the right fix for the oversell
race, because a single database can take an actual transaction lock. A
distributed lock only earns its keep once there is more than one process
or node that needs to coordinate over something a database transaction
can't reach -- which is what this module demonstrates in isolation.

The classic distributed-lock bug: holder A acquires a lock, then stalls
(GC pause, slow network, whatever) long enough for its lease to expire.
Holder B now acquires the same lock and starts working. When A finally
wakes up, it has no idea its lock expired -- it still thinks it's the
holder, and if it goes ahead and writes, it can clobber B's work. This is
the "zombie" write: a write from a holder that is no longer actually
current. A fencing token fixes this not by preventing the zombie write
from being *attempted*, but by letting the protected resource *reject* it:
every acquire hands out a strictly increasing integer, and the resource
only accepts a write whose token is higher than the highest one it has
already seen (see FencedResource.write). A's stale, lower token is
rejected even though A still believes it holds the lock.

`release` needs to delete the lock key only if it still holds *this*
holder's token -- otherwise a holder whose lease already expired and was
re-acquired by someone else could delete the new holder's lock out from
under it. The textbook way to do that atomically is a small Lua script
(GET, compare, DEL) via EVAL. This repo's fakeredis build has no `lupa`
(the optional C dependency fakeredis needs to execute Lua), so EVAL isn't
available under test. Rather than quietly dropping the atomicity
guarantee (a plain GET-then-DEL from Python has a race: the key could
change between the two calls), `release` uses redis-py's WATCH/MULTI/EXEC
optimistic-transaction primitive instead: WATCH the key, read it, and only
commit the DEL in a transaction that aborts if the key changed since the
WATCH. That is exactly the same atomicity a Lua script gives (nothing can
slip in between the compare and the delete), it just doesn't require Lua,
and it works unchanged against a real Redis server too.
"""

from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import WatchError

from echo.config import Settings


class DropLock:
    """A single-node Redis mutual-exclusion lock with a monotonic fencing
    token. `key` is caller-chosen (e.g. a drop id); the lock's own fence
    counter lives at `{key}:fence`."""

    def __init__(self, redis: Redis, ttl_ms: int):
        self._redis = redis
        self._ttl_ms = ttl_ms

    async def acquire(self, key: str) -> int | None:
        """Try to take the lock. The fence counter is incremented on every
        attempt -- win or lose -- before the SET NX, so a losing attempt
        never hands its token to anyone and can't be replayed, while two
        successful acquisitions of the same key are still guaranteed
        strictly increasing (gaps from losing attempts are fine; see the
        module docstring). Returns the fencing token on success, None if
        the key is already held."""
        token = await self._redis.incr(f"{key}:fence")
        acquired = await self._redis.set(key, str(token), nx=True, px=self._ttl_ms)
        if not acquired:
            return None
        return token

    async def release(self, key: str, token: int) -> bool:
        """Delete the lock only if it is still held by `token` -- see the
        module docstring for why this is a WATCH/MULTI/EXEC transaction
        rather than a plain GET-then-DEL or a Lua EVAL. Returns True iff
        the key was actually deleted."""
        token_str = str(token)
        async with self._redis.pipeline(transaction=True) as pipe:
            while True:
                try:
                    await pipe.watch(key)
                    current = await pipe.get(key)
                    if isinstance(current, bytes):
                        current = current.decode()
                    if current != token_str:
                        await pipe.unwatch()
                        return False
                    pipe.multi()
                    pipe.delete(key)
                    result = await pipe.execute()
                    return bool(result[0])
                except WatchError:
                    # The key changed between WATCH and EXEC (someone else
                    # acquired/released it) -- re-check its current value
                    # rather than assume anything about who holds it now.
                    continue


class FencedResource:
    """An in-memory stand-in for whatever a distributed lock is actually
    protecting. It never trusts "I hold the lock" on its own -- it only
    accepts a write whose fencing token is higher than the highest one it
    has already applied, which is what rejects a zombie write from a
    holder whose lease has already expired and been handed to someone
    else (see the module docstring)."""

    def __init__(self):
        self._value = None
        self._highest_seen = 0

    @property
    def value(self):
        return self._value

    def write(self, value, token: int) -> bool:
        if token > self._highest_seen:
            self._value = value
            self._highest_seen = token
            return True
        return False


def make_drop_lock_redis(settings: Settings) -> Redis | None:
    """Build the drop-lock redis client, or None when the lock is off.

    Mirrors make_fanout_redis/make_cache's "off by default" shape: with
    `drop_lock_enabled=False` this never even opens a connection, so an
    app that never uses DropLock (the default -- it is not in the claim
    path) is unaffected by Redis being unreachable.
    """
    if not settings.drop_lock_enabled:
        return None
    return Redis.from_url(settings.redis_url)


def get_drop_lock_redis(request: Request) -> Redis | None:
    return request.app.state.drop_lock_redis
