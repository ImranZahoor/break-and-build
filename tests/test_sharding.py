"""Stage-04e task 1: ShardRouter and the consistent-hash ring (sharding.py).

Pure logic only -- no app wiring yet (that's task 2) and no real database
connections. `create_async_engine` is lazy (it never connects at
construction time, only when a connection is actually checked out of the
pool), so building a sharded `ShardRouter` against syntactically-valid but
unreachable DSNs is safe here and never opens a socket -- these tests stay
connection-free the same way test_cache.py/test_locking.py do for Redis.
"""

from echo.sharding import (
    ShardRouter,
    _build_ring,
    _lookup,
    keys_moved_fraction,
    modulo_moved_fraction,
)

FAKE_DSNS = [
    "postgresql+asyncpg://fake:fake@shard-0.invalid:5432/db",
    "postgresql+asyncpg://fake:fake@shard-1.invalid:5432/db",
    "postgresql+asyncpg://fake:fake@shard-2.invalid:5432/db",
    "postgresql+asyncpg://fake:fake@shard-3.invalid:5432/db",
]


def test_unsharded_router_uses_primary_for_every_key():
    sentinel_factory = object()
    router = ShardRouter([], sentinel_factory)

    assert router.shard_count == 1
    assert router.all_sessionmakers() == [sentinel_factory]
    for key in (0, 1, 42, -7, 999_999):
        assert router.sessionmaker_for(key) is sentinel_factory
        assert router.shard_index_for(key) == 0


def test_shard_index_is_deterministic():
    ring_a = _build_ring(4)
    ring_b = _build_ring(4)

    for key in range(2_000):
        assert _lookup(ring_a, key) == _lookup(ring_b, key)


def test_distribution_roughly_even():
    ring = _build_ring(4)
    counts = [0, 0, 0, 0]
    total = 10_000

    for key in range(total):
        counts[_lookup(ring, key)] += 1

    even_share = total / 4
    for count in counts:
        assert 0.6 * even_share <= count <= 1.4 * even_share


def test_consistent_hashing_moves_bounded_fraction():
    sample_keys = range(10_000)

    consistent_fraction = keys_moved_fraction(4, 5, sample_keys)
    modulo_fraction = modulo_moved_fraction(4, 5, sample_keys)

    assert consistent_fraction < 0.35
    assert modulo_fraction > 0.7
    assert consistent_fraction < modulo_fraction


def test_sessionmaker_for_maps_to_shard_index():
    router = ShardRouter(FAKE_DSNS, unsharded_factory=object())

    assert router.shard_count == 4
    sessionmakers = router.all_sessionmakers()
    assert len(sessionmakers) == 4

    for key in range(200):
        index = router.shard_index_for(key)
        assert router.sessionmaker_for(key) is sessionmakers[index]
