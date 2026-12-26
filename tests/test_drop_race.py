"""Deterministic proof that the naive claim strategy oversells under
concurrent access from two independent database sessions.

This does not rely on timing or sleeps: it manually interleaves the two
halves of the naive check-then-act (read+check, then insert+increment+
commit) across two sessions opened from the `pg_schema` fixture, in the
exact order that produces a lost update: A reads, B reads, A writes, B
writes -- both sessions see the committed `claimed_count == 0` before
either commits, so both pass the capacity check and both insert.

The read/write halves are driven directly against the ORM models here
instead of through `drops_service.claim()`: that function does read,
check, write, and commit as one call with no seam to pause it mid-way
without adding a production-only hook. Mirroring its naive logic by hand
is the honest way to force the interleave deterministically. `claim()`
itself is still exercised afterward, confirming the service enforces
"sold out" against the now-oversold drop.

The proof of oversell here is the number of `DropClaim` rows actually
inserted (2, against capacity 1) -- not `drop.claimed_count` itself.
Both sessions load `claimed_count` while it's still 0, so each computes
the same new value (1) and commits a plain `UPDATE ... SET
claimed_count = 1` (an ORM attribute write is an absolute SET, not a
relative `claimed_count + 1`); whichever commits last just reasserts 1.
The counter ends up merely wrong (understated, hiding the lost update)
while the `drop_claims` table shows the real damage: two confirmed
claims against one slot.
"""

import asyncio

import pytest
from sqlalchemy import func, select

from echo.drops_service import AlreadyClaimed, ClaimError, SoldOut, claim
from echo.models import Drop, DropClaim, User


async def test_naive_strategy_oversells_under_interleave(pg_schema):
    maker = pg_schema

    async with maker() as setup:
        drop = Drop(title="race", capacity=1)
        user_a = User(username="race_a", password_hash="x")
        user_b = User(username="race_b", password_hash="x")
        user_c = User(username="race_c", password_hash="x")
        setup.add_all([drop, user_a, user_b, user_c])
        await setup.commit()
        drop_id = drop.id
        user_a_id, user_b_id, user_c_id = user_a.id, user_b.id, user_c.id

    session_a = maker()
    session_b = maker()
    try:
        # A-read, B-read: both see the committed claimed_count == 0, so
        # both pass the capacity check against capacity == 1.
        drop_a = await session_a.get(Drop, drop_id)
        drop_b = await session_b.get(Drop, drop_id)
        assert drop_a.claimed_count < drop_a.capacity
        assert drop_b.claimed_count < drop_b.capacity

        # A-write, B-write: each session's stale in-memory count still
        # says there's room, so each inserts its claim and commits.
        session_a.add(DropClaim(drop_id=drop_id, user_id=user_a_id))
        drop_a.claimed_count += 1
        await session_a.commit()

        session_b.add(DropClaim(drop_id=drop_id, user_id=user_b_id))
        drop_b.claimed_count += 1
        await session_b.commit()
    finally:
        await session_a.close()
        await session_b.close()

    async with maker() as verify:
        claim_count = await verify.scalar(
            select(func.count()).select_from(DropClaim).where(DropClaim.drop_id == drop_id)
        )
        final = await verify.get(Drop, drop_id)

        # Both claims were granted -- two confirmed DropClaim rows -- on a
        # drop with capacity 1. That's the oversell.
        assert claim_count == 2
        assert claim_count > final.capacity

        # The service still enforces capacity on fresh calls -- it's the
        # lost update during the race that oversold, not a permanently
        # broken check.
        with pytest.raises(SoldOut):
            await claim(verify, drop_id, user_c_id, "naive")


@pytest.mark.parametrize("strategy", ["row_lock", "atomic"])
async def test_concurrent_claims_never_oversell(pg_schema, strategy):
    """10 distinct users race for 3 slots: exactly 3 win, 7 get SoldOut,
    and the drop/claims end up consistent -- no oversell, no lost updates.

    Each claimant gets its own session from `pg_schema` (a real separate
    connection), so `asyncio.gather` genuinely races them against Postgres
    rather than against each other's Python-level state.
    """
    maker = pg_schema

    async with maker() as setup:
        drop = Drop(title="hot drop", capacity=3)
        setup.add(drop)
        users = [User(username=f"racer_{i}", password_hash="x") for i in range(10)]
        setup.add_all(users)
        await setup.commit()
        drop_id = drop.id
        user_ids = [u.id for u in users]

    async def attempt(user_id: int):
        async with maker() as session:
            try:
                return await claim(session, drop_id, user_id, strategy)
            except ClaimError as exc:
                return exc

    results = await asyncio.gather(*(attempt(uid) for uid in user_ids))

    successes = [r for r in results if isinstance(r, Drop)]
    sold_out = [r for r in results if isinstance(r, SoldOut)]
    assert len(successes) == 3
    assert len(sold_out) == 7

    async with maker() as verify:
        final = await verify.get(Drop, drop_id)
        claim_count = await verify.scalar(
            select(func.count()).select_from(DropClaim).where(DropClaim.drop_id == drop_id)
        )
        assert final.claimed_count == 3
        assert claim_count == 3


@pytest.mark.parametrize("strategy", ["row_lock", "atomic"])
async def test_same_user_concurrent_double_claim(pg_schema, strategy):
    """One user fires 4 concurrent claims on the same drop: exactly one
    succeeds and the rest come back AlreadyClaimed -- never a second
    DropClaim row, never a double increment. This pins that the atomic
    path converts a DropClaim PK IntegrityError into AlreadyClaimed.
    """
    maker = pg_schema

    async with maker() as setup:
        drop = Drop(title="one fan", capacity=5)
        user = User(username="eager_fan", password_hash="x")
        setup.add_all([drop, user])
        await setup.commit()
        drop_id = drop.id
        user_id = user.id

    async def attempt():
        async with maker() as session:
            try:
                return await claim(session, drop_id, user_id, strategy)
            except ClaimError as exc:
                return exc

    results = await asyncio.gather(*(attempt() for _ in range(4)))

    successes = [r for r in results if isinstance(r, Drop)]
    already_claimed = [r for r in results if isinstance(r, AlreadyClaimed)]
    assert len(successes) == 1
    assert len(already_claimed) == 3

    async with maker() as verify:
        final = await verify.get(Drop, drop_id)
        claim_count = await verify.scalar(
            select(func.count()).select_from(DropClaim).where(DropClaim.drop_id == drop_id)
        )
        assert final.claimed_count == 1
        assert claim_count == 1
