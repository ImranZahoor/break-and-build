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
        raise NotImplementedError("row_lock claim strategy is not implemented yet")
    if strategy == "atomic":
        raise NotImplementedError("atomic claim strategy is not implemented yet")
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
