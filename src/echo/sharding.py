"""Horizontal database sharding via consistent hashing.

Stage-04e: once a single Postgres primary can't take any more write
throughput, the fix is to split user-keyed rows across N independent
databases ("shards") instead of one. `ShardRouter` is the piece that
decides, for a given key (a user id), which shard owns it -- everything
else (query routing in Task 2, the scatter-gather feed in Task 3) is built
on top of this.

This module is pure logic: the ring (`_build_ring`/`_lookup`) and
`ShardRouter.shard_index_for` never touch a network; only `ShardRouter`'s
sharded-mode `__init__` creates `AsyncEngine`s, and `create_async_engine`
itself is lazy -- it never opens a connection until one is actually
checked out of the pool.

`shard_database_urls` defaults to `[]` (see config.py): empty means
unsharded, and `ShardRouter` then wraps the existing primary/replica
sessionmaker (`echo.db.async_session_factory`) unchanged, so every
pre-4e test and route is unaffected. A non-empty list of N DSNs switches
every method into sharded mode.
"""

import bisect
import hashlib
from collections.abc import Iterable

from fastapi import Request
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)

from echo import db
from echo.config import Settings

# Virtual nodes per shard on the hash ring. Hashing each shard once would
# give it one arc of the ring -- uneven in practice, and resharding would
# move keys unpredictably. V copies per shard spread each shard's share
# across many small arcs, which (a) evens out the distribution (variance
# shrinks as V grows) and (b) bounds how many keys move when a shard is
# added or removed -- only the keys that land in the new/removed shard's
# arcs move, not an unrelated chunk of everyone else's.
V = 150


def _hash(s: str) -> int:
    """A stable integer hash, independent of PYTHONHASHSEED (unlike the
    builtin `hash()`), so the ring is reproducible across processes --
    required for every app instance to route a given key to the same
    shard."""
    digest = hashlib.blake2b(s.encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big")


def _build_ring(shard_count: int) -> list[tuple[int, int]]:
    """Build the consistent-hash ring for `shard_count` shards: a sorted
    list of (ring_point, shard_index) pairs, V virtual nodes per shard."""
    ring = [
        (_hash(f"{index}#{v}"), index)
        for index in range(shard_count)
        for v in range(V)
    ]
    ring.sort()
    return ring


def _lookup(ring: list[tuple[int, int]], key: int) -> int:
    """Walk the ring clockwise from `key`'s hash to the first virtual
    node at or past it, wrapping around to the first node if `key` hashes
    past every point -- the ring is circular, not a line."""
    h = _hash(str(key))
    i = bisect.bisect_left(ring, h, key=lambda point: point[0])
    if i == len(ring):
        i = 0
    return ring[i][1]


class ShardRouter:
    """Routes a key (a user id) to the shard that owns it.

    `shard_dsns` empty -> unsharded mode: every method behaves as if
    there were exactly one shard, backed by `unsharded_factory` (the real
    primary sessionmaker) -- this is the default, and it's what keeps
    every pre-4e route working unchanged. `shard_dsns` non-empty ->
    sharded mode: one `AsyncEngine`/`async_sessionmaker` per DSN, routed
    via the consistent-hash ring.
    """

    def __init__(
        self,
        shard_dsns: list[str],
        unsharded_factory: async_sessionmaker,
    ) -> None:
        self._unsharded = len(shard_dsns) == 0
        if self._unsharded:
            self._unsharded_factory = unsharded_factory
            self._engines: list[AsyncEngine] = []
            self._sessionmakers: list[async_sessionmaker] = []
            self._ring: list[tuple[int, int]] = []
        else:
            self._unsharded_factory = None
            self._engines = [create_async_engine(dsn) for dsn in shard_dsns]
            self._sessionmakers = [
                async_sessionmaker(engine, expire_on_commit=False)
                for engine in self._engines
            ]
            self._ring = _build_ring(len(shard_dsns))

    def shard_index_for(self, key: int) -> int:
        """The shard index `key` hashes to. Always 0 in unsharded mode --
        there is only one logical shard."""
        if self._unsharded:
            return 0
        return _lookup(self._ring, key)

    def sessionmaker_for(self, key: int) -> async_sessionmaker:
        """The sessionmaker that owns `key`: the unsharded factory in
        unsharded mode, else the shard at `shard_index_for(key)`."""
        if self._unsharded:
            return self._unsharded_factory
        return self._sessionmakers[self.shard_index_for(key)]

    def all_sessionmakers(self) -> list[async_sessionmaker]:
        """Every shard's sessionmaker, in index order -- what the
        scatter-gather feed (Task 3) iterates. A single-element list of
        the unsharded factory when unsharded."""
        if self._unsharded:
            return [self._unsharded_factory]
        return list(self._sessionmakers)

    @property
    def shard_count(self) -> int:
        return 1 if self._unsharded else len(self._sessionmakers)

    async def dispose(self) -> None:
        """Dispose every engine this router created. No-op in unsharded
        mode: it never created the primary engine, so it doesn't own it
        and must not dispose it out from under the rest of the app."""
        if self._unsharded:
            return
        for engine in self._engines:
            await engine.dispose()


def make_shard_router(settings: Settings) -> ShardRouter:
    """Build the app's ShardRouter. Mirrors make_fanout_redis's shape:
    reads `settings.shard_database_urls`, which defaults to `[]` (off),
    so an unsharded app always gets a router that just wraps the real
    primary sessionmaker."""
    return ShardRouter(settings.shard_database_urls, db.async_session_factory)


def get_shard_router(request: Request) -> ShardRouter:
    return request.app.state.shard_router


def keys_moved_fraction(
    old_count: int, new_count: int, sample_keys: Iterable[int]
) -> float:
    """Fraction of `sample_keys` whose owning shard index changes when the
    ring is rebuilt from `old_count` to `new_count` shards. Used by tests
    and docs to demonstrate consistent hashing's bounded-movement property
    against modulo's (see `modulo_moved_fraction`)."""
    old_ring = _build_ring(old_count)
    new_ring = _build_ring(new_count)
    keys = list(sample_keys)
    if not keys:
        return 0.0
    moved = sum(
        1 for key in keys if _lookup(old_ring, key) != _lookup(new_ring, key)
    )
    return moved / len(keys)


def modulo_moved_fraction(
    old_count: int, new_count: int, sample_keys: Iterable[int]
) -> float:
    """Same as `keys_moved_fraction`, but for naive `key % n` routing --
    the contrast that shows why consistent hashing is worth it: changing
    `n` reshuffles nearly every key's `key % n`, while the ring only moves
    the keys that actually belong to the added/removed shard."""
    keys = list(sample_keys)
    if not keys:
        return 0.0
    moved = sum(1 for key in keys if key % old_count != key % new_count)
    return moved / len(keys)
