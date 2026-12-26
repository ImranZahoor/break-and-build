"""Reproduce a real Postgres deadlock between two transactions locking two
drop rows in opposite order, and show that a consistent (ascending id)
lock-acquisition order avoids it.

Both tests use an `asyncio.Barrier(2)` so that each session is guaranteed
to be holding its FIRST lock before either one reaches for its second --
without that, the two coroutines' first `SELECT ... FOR UPDATE` calls can
finish in either order and the second lock might never be contested at
all, making the deadlock non-deterministic (flaky, not reproduced).

Postgres's `deadlock_timeout` defaults to 1s, so
`test_opposite_order_locking_deadlocks` takes about that long -- that is
expected, not a hang.
"""

import asyncio

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from echo.drops_service import lock_drops
from echo.models import Drop


def _is_deadlock(exc: DBAPIError) -> bool:
    """True if `exc` wraps Postgres's deadlock_detected error (SQLSTATE 40P01).

    asyncpg exposes the SQLSTATE as `sqlstate` on the original driver
    exception; fall back to `pgcode` in case a different driver/version
    surfaces it under that name instead.
    """
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return sqlstate == "40P01"


async def test_opposite_order_locking_deadlocks(pg_schema):
    maker = pg_schema

    async with maker() as setup:
        drop_a = Drop(title="drop a", capacity=5)
        drop_b = Drop(title="drop b", capacity=5)
        setup.add_all([drop_a, drop_b])
        await setup.commit()
        # Ensure a's id really is lower than b's id (insertion order should
        # already guarantee this, but make the intent explicit).
        a_id, b_id = sorted([drop_a.id, drop_b.id])

    barrier = asyncio.Barrier(2)

    async def lock_a_then_b():
        session = maker()
        try:
            async with session.begin():
                await session.scalar(
                    select(Drop).where(Drop.id == a_id).with_for_update()
                )
                await barrier.wait()
                await session.scalar(
                    select(Drop).where(Drop.id == b_id).with_for_update()
                )
        finally:
            await session.rollback()
            await session.close()

    async def lock_b_then_a():
        session = maker()
        try:
            async with session.begin():
                await session.scalar(
                    select(Drop).where(Drop.id == b_id).with_for_update()
                )
                await barrier.wait()
                await session.scalar(
                    select(Drop).where(Drop.id == a_id).with_for_update()
                )
        finally:
            await session.rollback()
            await session.close()

    results = await asyncio.gather(
        lock_a_then_b(), lock_b_then_a(), return_exceptions=True
    )

    deadlocks = [r for r in results if isinstance(r, DBAPIError) and _is_deadlock(r)]
    survivors = [r for r in results if r is None]

    assert len(deadlocks) == 1, f"expected exactly one deadlock, got: {results!r}"
    assert len(survivors) == 1, f"expected the other side to complete, got: {results!r}"


async def test_ordered_locking_does_not_deadlock(pg_schema):
    maker = pg_schema

    async with maker() as setup:
        drop_a = Drop(title="drop a", capacity=5)
        drop_b = Drop(title="drop b", capacity=5)
        setup.add_all([drop_a, drop_b])
        await setup.commit()
        a_id, b_id = sorted([drop_a.id, drop_b.id])

    barrier = asyncio.Barrier(2)

    async def run(ids):
        session = maker()
        try:
            async with session.begin():
                await barrier.wait()
                await lock_drops(session, ids)
        finally:
            await session.close()

    results = await asyncio.gather(
        run([a_id, b_id]), run([b_id, a_id]), return_exceptions=True
    )

    for r in results:
        if isinstance(r, BaseException):
            raise r
