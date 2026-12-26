"""Drops: limited-capacity claims.

The claim race (two requests both reading the same `claimed_count`, both
passing the capacity check, and both inserting) is now fixable:
`Settings.drop_claim_strategy` selects which claim implementation
`claim_drop` uses (see drops_service.py). "naive" -- the stage-01 raced
check-then-act -- stays the default, so the oversell break stays
reproducible for teaching and every pre-04d test is unchanged.

The "already claimed" check (same user claiming twice) is a different
thing: it's single-threaded correctness, guarded by looking up the
`DropClaim` composite PK (drop_id, user_id) before touching capacity at
all, and is the same across every strategy.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from echo.config import Settings, get_settings
from echo.db import get_read_session, get_session
from echo.drops_service import AlreadyClaimed, DropNotFound, SoldOut, claim
from echo.models import Drop, User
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
    settings: Settings = Depends(get_settings),
) -> Drop:
    try:
        return await claim(db, drop_id, user.id, settings.drop_claim_strategy)
    except DropNotFound:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="drop not found"
        ) from None
    except AlreadyClaimed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="already claimed"
        ) from None
    except SoldOut:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="sold out") from None
