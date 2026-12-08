"""Session storage, pluggable between in-process memory and Redis.

Stage-01 assumption: sessions lived in a per-app-instance in-memory dict, not
a shared/external store. That's fine for a single process, but breaks the
moment a load balancer puts two instances behind it (see
docs/stages/stage-03-findings.md): a token created by one instance is
invisible to the other.

The fix is a `SessionStore` interface with two implementations:
`InMemorySessionStore` (the stage-01 dict, kept as the default so the break
stays reproducible for teaching) and `RedisSessionStore` (token -> user_id in
Redis, visible to every instance pointed at the same Redis). Which one a
running app uses is picked by `Settings.session_backend` via
`make_session_store()`.
"""

import secrets
from typing import Protocol

from fastapi import Cookie, Depends, HTTPException, Request, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from echo.config import Settings
from echo.db import get_read_session, get_session
from echo.models import User

SESSION_COOKIE_NAME = "echo_session"

# How long a session token stays valid in the redis backend. The in-memory
# backend has no equivalent (process restart clears it implicitly).
SESSION_TTL_SECONDS = 60 * 60 * 24 * 7


class SessionStore(Protocol):
    """Token -> user_id store. All methods are async so both backends share
    one call shape regardless of whether they talk to a dict or a network."""

    async def create(self, user_id: int) -> str: ...

    async def get(self, token: str) -> int | None: ...

    async def delete(self, token: str) -> None: ...


class InMemorySessionStore:
    """The stage-01 store: a plain dict living in one process's memory.

    Kept as the default backend so the horizontal-scaling break stays
    reproducible; see docs/stages/stage-03-findings.md.
    """

    def __init__(self) -> None:
        self._tokens: dict[str, int] = {}

    async def create(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        self._tokens[token] = user_id
        return token

    async def get(self, token: str) -> int | None:
        return self._tokens.get(token)

    async def delete(self, token: str) -> None:
        self._tokens.pop(token, None)


class RedisSessionStore:
    """Token -> user_id store backed by redis.asyncio.

    Any number of instances pointed at the same Redis share state, which is
    the whole point: a token created by one app process is resolvable by
    another.
    """

    def __init__(self, client: Redis, ttl_seconds: int = SESSION_TTL_SECONDS) -> None:
        self._client = client
        self._ttl_seconds = ttl_seconds

    async def create(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        await self._client.set(token, user_id, ex=self._ttl_seconds)
        return token

    async def get(self, token: str) -> int | None:
        value = await self._client.get(token)
        if value is None:
            return None
        return int(value)

    async def delete(self, token: str) -> None:
        await self._client.delete(token)


def make_session_store(settings: Settings) -> SessionStore:
    """Build the SessionStore the given settings select."""
    if settings.session_backend == "redis":
        client = Redis.from_url(settings.redis_url)
        return RedisSessionStore(client)
    return InMemorySessionStore()


def get_session_store(request: Request) -> SessionStore:
    return request.app.state.session_store


async def _resolve_current_user(
    echo_session: str | None, store: SessionStore, db: AsyncSession
) -> User:
    """Shared lookup behind `current_user`/`current_user_read`: resolve the
    logged-in User from the `echo_session` cookie, or 401."""
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED, detail="not authenticated"
    )

    if echo_session is None:
        raise unauthorized

    user_id = await store.get(echo_session)
    if user_id is None:
        raise unauthorized

    user = await db.get(User, user_id)
    if user is None:
        raise unauthorized

    return user


async def current_user(
    echo_session: str | None = Cookie(default=None),
    store: SessionStore = Depends(get_session_store),
    db: AsyncSession = Depends(get_session),
) -> User:
    """Auth dependency for write routes: looks the user up via the primary."""
    return await _resolve_current_user(echo_session, store, db)


async def current_user_read(
    echo_session: str | None = Cookie(default=None),
    store: SessionStore = Depends(get_session_store),
    db: AsyncSession = Depends(get_read_session),
) -> User:
    """Auth dependency for read-only routes (the feed, /me): looks the user
    up via the read session instead of the primary."""
    return await _resolve_current_user(echo_session, store, db)
