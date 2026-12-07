"""In-process session store.

Deliberate stage-01 assumption: sessions live in a per-app-instance in-memory
dict, not a shared/external store (no Redis, no JWT). This is fine for a
single process; a later horizontal-scaling module replaces it. Keeping the
store on `app.state` means each test's app gets a fresh store, so sessions
never leak between tests.
"""

import secrets

from fastapi import Cookie, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from echo.db import get_session
from echo.models import User

SESSION_COOKIE_NAME = "echo_session"


class SessionStore:
    """In-memory token -> user_id store."""

    def __init__(self) -> None:
        self._tokens: dict[str, int] = {}

    def create(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        self._tokens[token] = user_id
        return token

    def get(self, token: str) -> int | None:
        return self._tokens.get(token)

    def delete(self, token: str) -> None:
        self._tokens.pop(token, None)


def get_session_store(request: Request) -> SessionStore:
    return request.app.state.session_store


async def current_user(
    echo_session: str | None = Cookie(default=None),
    store: SessionStore = Depends(get_session_store),
    db: AsyncSession = Depends(get_session),
) -> User:
    """Resolve the logged-in User from the `echo_session` cookie, or 401."""
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED, detail="not authenticated"
    )

    if echo_session is None:
        raise unauthorized

    user_id = store.get(echo_session)
    if user_id is None:
        raise unauthorized

    user = await db.get(User, user_id)
    if user is None:
        raise unauthorized

    return user
