"""Stage-04d task 4: a standalone Redis distributed lock with a monotonic
fencing token (locking.py). This is the 4d.4 teaching payload -- distributed
locking, fencing tokens, zombie writes -- and stands on its own: it is not
wired into the claim path (see config.py's drop_lock_enabled comment), so
these tests exercise DropLock/FencedResource/make_drop_lock_redis directly,
the same way test_cache.py exercises RedisCache/make_cache directly.

fakeredis's async interface stands in for a real redis server; these tests
never require one running. Note: this repo's fakeredis build has no `lupa`,
so EVAL/Lua scripting isn't available (see locking.py's release() docstring
for why it uses WATCH/MULTI/EXEC instead -- same atomicity, no Lua).
"""

import fakeredis
import pytest_asyncio

from echo.config import Settings
from echo.locking import DropLock, FencedResource, make_drop_lock_redis

DATABASE_URL = "postgresql+asyncpg://echo:echo@localhost:5442/echo"


@pytest_asyncio.fixture
async def redis():
    client = fakeredis.FakeAsyncRedis()
    try:
        yield client
    finally:
        await client.aclose()


async def test_acquire_returns_monotonic_fencing_tokens(redis):
    lock = DropLock(redis, ttl_ms=10_000)

    first_token = await lock.acquire("drop:1")
    assert first_token is not None

    released = await lock.release("drop:1", first_token)
    assert released is True

    second_token = await lock.acquire("drop:1")
    assert second_token is not None
    assert second_token > first_token


async def test_acquire_blocks_second_holder_until_release(redis):
    lock = DropLock(redis, ttl_ms=10_000)

    first_token = await lock.acquire("drop:1")
    assert first_token is not None

    blocked = await lock.acquire("drop:1")
    assert blocked is None

    released = await lock.release("drop:1", first_token)
    assert released is True

    third_token = await lock.acquire("drop:1")
    assert third_token is not None


async def test_release_requires_matching_token(redis):
    lock = DropLock(redis, ttl_ms=10_000)

    token = await lock.acquire("drop:1")
    assert token is not None

    wrong_release = await lock.release("drop:1", token + 999)
    assert wrong_release is False

    # Still held -- a second acquire is still blocked.
    still_blocked = await lock.acquire("drop:1")
    assert still_blocked is None

    right_release = await lock.release("drop:1", token)
    assert right_release is True


async def test_fencing_rejects_zombie_write(redis):
    lock = DropLock(redis, ttl_ms=10_000)
    resource = FencedResource()

    # Holder 1 acquires, then its lease expires (simulated: it never
    # releases, we just let its token go stale) before it gets around to
    # writing -- a "zombie" write-in-flight.
    token1 = await lock.acquire("drop:1")
    assert token1 is not None
    await redis.delete("drop:1")  # simulate PX expiry

    # Holder 2 acquires the now-free key and writes first.
    token2 = await lock.acquire("drop:1")
    assert token2 is not None
    assert token2 > token1

    accepted = resource.write("B", token2)
    assert accepted is True
    assert resource.value == "B"

    # Holder 1 wakes up and finally writes with its stale token -- this is
    # the zombie write FencedResource must reject.
    rejected = resource.write("A", token1)
    assert rejected is False
    assert resource.value == "B"


def test_make_drop_lock_redis_off_by_default():
    settings = Settings(database_url=DATABASE_URL, drop_lock_enabled=False)
    assert make_drop_lock_redis(settings) is None
