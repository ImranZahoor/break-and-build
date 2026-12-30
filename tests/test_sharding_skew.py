"""Stage-04e task 4 (4e.2 teaching payload): data skew / hot shards and
resharding movement.

Pure-function tests over the consistent-hash ring built in Task 1
(`echo.sharding`) -- no DB, no app wiring, no route changes. Same
connection-free pattern as test_sharding.py: `ShardRouter` built against
syntactically-valid but unreachable DSNs, since `create_async_engine`
never opens a socket until a connection is checked out.
"""

from echo.sharding import ShardRouter, keys_moved_fraction, modulo_moved_fraction

FAKE_DSNS = [
    "postgresql+asyncpg://fake:fake@shard-0.invalid:5432/db",
    "postgresql+asyncpg://fake:fake@shard-1.invalid:5432/db",
    "postgresql+asyncpg://fake:fake@shard-2.invalid:5432/db",
    "postgresql+asyncpg://fake:fake@shard-3.invalid:5432/db",
]


def test_skewed_keys_create_a_hot_shard():
    """Consistent hashing balances the number of KEYS per shard, not the
    LOAD -- when the per-key load is itself skewed (a celebrity/power-user
    pattern, same shape as the 4b hot-key problem), one shard ends up
    doing far more work than the others even though keys landed fairly.

    3 power users each own 5000 rows; 1000 ordinary users each own 1 row.
    Explicit, deterministic ids so the shard assignment is reproducible.
    """
    router = ShardRouter(FAKE_DSNS, unsharded_factory=object())

    power_user_ids = [1_000_000_001, 1_000_000_002, 1_000_000_003]
    power_user_rows = 5000
    ordinary_user_ids = range(1, 1001)  # 1000 ordinary users, 1 row each

    rows_per_shard = [0, 0, 0, 0]
    key_count_per_shard = [0, 0, 0, 0]
    for uid in power_user_ids:
        shard = router.shard_index_for(uid)
        rows_per_shard[shard] += power_user_rows
        key_count_per_shard[shard] += 1
    for uid in ordinary_user_ids:
        shard = router.shard_index_for(uid)
        rows_per_shard[shard] += 1
        key_count_per_shard[shard] += 1

    total_rows = power_user_rows * len(power_user_ids) + len(ordinary_user_ids)
    total_keys = len(power_user_ids) + len(ordinary_user_ids)
    even_row_share = total_rows / router.shard_count
    even_key_share = total_keys / router.shard_count

    # The KEYS are spread fairly -- every shard gets a plausible share of
    # distinct user ids, nowhere near all of them landing on one shard.
    for key_count in key_count_per_shard:
        assert 0.5 * even_key_share <= key_count <= 1.8 * even_key_share

    # But the LOAD is not: at least one power user's 5000 rows land
    # wholly on a single shard (consistent hashing routes a whole key to
    # one shard, it never splits a key's rows across shards), so the
    # busiest shard carries a disproportionate share of total rows --
    # well above an even 1/N -- despite the fair key distribution above.
    busiest_shard_rows = max(rows_per_shard)
    assert busiest_shard_rows > 1.5 * even_row_share


def test_adding_a_shard_moves_bounded_keys_consistent_vs_modulo():
    """4e.2 resharding-cost demonstration: growing the cluster from 4 to 5
    shards should relocate only the keys that land in the new shard's
    ring arcs under consistent hashing (roughly 1/(N+1) of keys), while
    naive `key % n` modulo routing reshuffles almost every key, because
    changing `n` changes nearly every key's remainder.

    This reuses Task 1's `keys_moved_fraction`/`modulo_moved_fraction`
    helpers over the same kind of realistic key sample as Task 1's ring
    test -- it is intentionally similar, but here it stands as the
    explicit resharding-cost teaching point for 4e.2, not just a ring
    sanity check.
    """
    sample_keys = range(10_000)

    consistent_fraction = keys_moved_fraction(4, 5, sample_keys)
    modulo_fraction = modulo_moved_fraction(4, 5, sample_keys)

    # Expected ~0.2 (close to 1/5); bounded well below modulo's near-total
    # reshuffle.
    assert consistent_fraction < 0.35
    assert modulo_fraction > 0.7
    assert consistent_fraction < modulo_fraction
