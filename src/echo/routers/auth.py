"""Signup, login, logout, and the /me endpoint."""

from fastapi import APIRouter, Cookie, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from echo.db import get_session
from echo.models import User
from echo.schemas import UserCredentials, UserCreate, UserPublic
from echo.security import DUMMY_PASSWORD_HASH, hash_password, verify_password
from echo.sessions import (
    SESSION_COOKIE_NAME,
    SessionStore,
    current_user_read,
    get_session_store,
)

router = APIRouter()


@router.post("/auth/signup", response_model=UserPublic, status_code=status.HTTP_201_CREATED)
async def signup(
    payload: UserCreate,
    db: AsyncSession = Depends(get_session),
    store: SessionStore = Depends(get_session_store),
) -> User:
    user = User(username=payload.username, password_hash=hash_password(payload.password))
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="username already taken"
        )

    # Read-your-writes: a just-created user's row might not have reached a
    # lagging replica yet. Marking it here (in addition to login below)
    # covers signup even before a session exists for it.
    await store.mark_recent_write(user.id)
    return user


@router.post("/auth/login", response_model=UserPublic)
async def login(
    payload: UserCredentials,
    response: Response,
    db: AsyncSession = Depends(get_session),
    store: SessionStore = Depends(get_session_store),
) -> User:
    result = await db.execute(select(User).where(User.username == payload.username))
    user = result.scalar_one_or_none()

    if user is None:
        # No such user: still run a verify (against a fixed dummy hash) so
        # this path costs the same as a wrong-password attempt and doesn't
        # leak whether the username exists via response timing.
        verify_password(payload.password, DUMMY_PASSWORD_HASH)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials"
        )

    if not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials"
        )

    token = await store.create(user.id)
    response.set_cookie(SESSION_COOKIE_NAME, token, httponly=True, samesite="lax")

    # Read-your-writes: the immediate auth lookup behind current_user_read
    # (/me, /feed) must resolve against the primary, or a user who just
    # signed up and logged in can get a false 401 from replica lag.
    await store.mark_recent_write(user.id)
    return user


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    response: Response,
    store: SessionStore = Depends(get_session_store),
    echo_session: str | None = Cookie(default=None),
) -> None:
    if echo_session is not None:
        await store.delete(echo_session)
    response.delete_cookie(SESSION_COOKIE_NAME)


@router.get("/me", response_model=UserPublic)
async def me(user: User = Depends(current_user_read)) -> User:
    return user
