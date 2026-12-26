"""Drop claim logic, selected by `Settings.drop_claim_strategy`.

`claim()` is the single entry point the router calls. It performs the
claim per `strategy` and either returns the refreshed `Drop` (committing
first) or raises a `ClaimError` subclass (leaving `db` uncommitted).

"naive" is the stage-01 raced check-then-act -- moved here verbatim from
the router, not rewritten -- kept as the default strategy so the oversell
break stays reproducible for teaching and every pre-04d test is
unchanged. "row_lock" and "atomic" are the fixes a later task
implements; see docs/stages/stage-04d-concurrency.md.
"""

from collections.abc import Iterable

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from echo.models import Drop, DropClaim


class ClaimError(Exception):
    """Base for claim failures; the router maps subclasses to HTTP responses."""


class DropNotFound(ClaimError):
    """No drop with this id."""


class AlreadyClaimed(ClaimError):
    """This user already holds a claim on this drop."""


class SoldOut(ClaimError):
    """Capacity is full."""


async def claim(db: AsyncSession, drop_id: int, user_id: int, strategy: str) -> Drop:
    """Claim a slot on `drop_id` for `user_id`, using `strategy`."""
    if strategy == "naive":
        return await _claim_naive(db, drop_id, user_id)
    if strategy == "row_lock":
        return await _claim_row_lock(db, drop_id, user_id)
    if strategy == "atomic":
        return await _claim_atomic(db, drop_id, user_id)
    raise ValueError(f"unknown drop_claim_strategy: {strategy!r}")


async def _claim_naive(db: AsyncSession, drop_id: int, user_id: int) -> Drop:
    """STAGE-01: naive check-then-act, raced on purpose.

    Read `claimed_count`, compare it to `capacity`, then insert a
    `DropClaim` and increment the counter. Correct with a single
    claimant at a time; under concurrent claims from different users it
    has a lost-update/oversell race (two callers can both read the same
    `claimed_count`, both pass the capacity check, and both insert).
    That race is the teaching payload of a later module -- do not add
    `SELECT ... FOR UPDATE`, an atomic conditional UPDATE, or
    serializable isolation here.

    The "already claimed" check (same user claiming twice) is a
    different thing: it's single-threaded correctness, guarded by
    looking up the `DropClaim` composite PK (drop_id, user_id) before
    touching capacity at all, and is fine to keep.
    """
    drop = await db.get(Drop, drop_id)
    if drop is None:
        raise DropNotFound()

    existing = await db.get(DropClaim, (drop_id, user_id))
    if existing is not None:
        raise AlreadyClaimed()

    if drop.claimed_count >= drop.capacity:
        raise SoldOut()

    db.add(DropClaim(drop_id=drop_id, user_id=user_id))
    drop.claimed_count += 1
    await db.commit()
    await db.refresh(drop)
    return drop


async def lock_drops(db: AsyncSession, drop_ids: Iterable[int]) -> list[Drop]:
    """Lock the named drops with `FOR UPDATE` in ascending id order.

    A consistent global lock-acquisition order (always ascending id,
    regardless of which order callers name the ids in) is what prevents
    two transactions from forming a wait cycle and deadlocking -- see
    `tests/test_drop_deadlock.py`.
    """
    result = await db.scalars(
        select(Drop).where(Drop.id.in_(sorted(drop_ids))).order_by(Drop.id).with_for_update()
    )
    return list(result)


async def _claim_row_lock(db: AsyncSession, drop_id: int, user_id: int) -> Drop:
    """STAGE-04D fix 1: `SELECT ... FOR UPDATE` the drop row first.

    Locking the row before the capacity check serializes concurrent
    claimants on the same drop -- a second transaction's `FOR UPDATE`
    blocks until the first commits (releasing the lock), so it never
    reads a stale `claimed_count`. The already-claimed check still runs
    under the lock, and is backstopped by catching the `DropClaim` PK
    `IntegrityError` in case two concurrent claims from the same user
    both get past the `db.get` check before either inserts.
    """
    drop = await db.scalar(select(Drop).where(Drop.id == drop_id).with_for_update())
    if drop is None:
        raise DropNotFound()

    existing = await db.get(DropClaim, (drop_id, user_id))
    if existing is not None:
        raise AlreadyClaimed()

    if drop.claimed_count >= drop.capacity:
        raise SoldOut()

    db.add(DropClaim(drop_id=drop_id, user_id=user_id))
    drop.claimed_count += 1
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise AlreadyClaimed() from None
    await db.refresh(drop)
    return drop


async def _claim_atomic(db: AsyncSession, drop_id: int, user_id: int) -> Drop:
    """STAGE-04D fix 2: no row lock -- insert the claim speculatively and
    let a single conditional `UPDATE` do the capacity check and increment
    atomically in the database, instead of in Python.

    Order matters:

    1. An up-front existence check (`db.get`) distinguishes a missing
       drop (`DropNotFound`) from a real-but-full one (`SoldOut`) --
       the conditional UPDATE below can't tell those apart on its own,
       since both match zero rows.
    2. Insert the `DropClaim` and flush it. A same-user double claim
       hits the composite PK and raises `IntegrityError`; roll back and
       report `AlreadyClaimed` before touching capacity at all.
    3. `UPDATE drops SET claimed_count = claimed_count + 1 WHERE id =
       :drop_id AND claimed_count < capacity` -- a relative increment
       computed by Postgres, not a Python read-modify-write, so it can't
       lose an update. If capacity is already full the WHERE clause
       matches no rows; roll back (undoing the speculative insert, so a
       sold-out claimant leaves no orphan `DropClaim`) and report
       `SoldOut`.
    4. Otherwise the insert and the increment commit together as one
       transaction -- there is never a claim row without the matching
       increment, and never an oversell.
    """
    drop = await db.get(Drop, drop_id)
    if drop is None:
        raise DropNotFound()

    db.add(DropClaim(drop_id=drop_id, user_id=user_id))
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise AlreadyClaimed() from None

    result = await db.execute(
        update(Drop)
        .where(Drop.id == drop_id, Drop.claimed_count < Drop.capacity)
        .values(claimed_count=Drop.claimed_count + 1)
    )
    if result.rowcount == 0:
        await db.rollback()
        raise SoldOut()

    await db.commit()
    await db.refresh(drop)
    return drop
