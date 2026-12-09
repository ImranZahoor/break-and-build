"""Drops: limited-capacity claims.

The claim endpoint is deliberately the naive check-then-act: read
`claimed_count`, compare it to `capacity`, then insert a `DropClaim` and
increment the counter. Correct with a single claimant at a time; under
concurrent claims from different users it has a lost-update/oversell race
(two requests can both read the same `claimed_count`, both pass the
capacity check, and both insert). That race is the teaching payload of a
later module -- do not add `SELECT ... FOR UPDATE`, an atomic conditional
UPDATE, or serializable isolation here.

The "already claimed" check (same user claiming twice) is a different
thing: it's single-threaded correctness, guarded by looking up the
`DropClaim` composite PK (drop_id, user_id) before touching capacity at
all, and is fine to keep.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from echo.db import get_read_session, get_session
from echo.models import Drop, DropClaim, User
from echo.schemas import DropCreate, DropPublic
from echo.sessions import current_user

router = APIRouter()


@router.post("/drops", response_model=DropPublic, status_code=status.HTTP_201_CREATED)
async def create_drop(
    drop_in: DropCreate,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> Drop:
    drop = Drop(title=drop_in.title, capacity=drop_in.capacity)
    db.add(drop)
    await db.commit()
    await db.refresh(drop)
    return drop


@router.get("/drops/{drop_id}", response_model=DropPublic)
async def get_drop(drop_id: int, db: AsyncSession = Depends(get_read_session)) -> Drop:
    drop = await db.get(Drop, drop_id)
    if drop is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="drop not found")
    return drop


@router.post(
    "/drops/{drop_id}/claim", response_model=DropPublic, status_code=status.HTTP_201_CREATED
)
async def claim_drop(
    drop_id: int,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> Drop:
    drop = await db.get(Drop, drop_id)
    if drop is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="drop not found")

    existing = await db.get(DropClaim, (drop_id, user.id))
    if existing is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="already claimed")

    # STAGE-01: naive check-then-act, raced on purpose, fixed in a later module
    if drop.claimed_count >= drop.capacity:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="sold out")

    db.add(DropClaim(drop_id=drop_id, user_id=user.id))
    drop.claimed_count += 1
    await db.commit()
    await db.refresh(drop)
    return drop
