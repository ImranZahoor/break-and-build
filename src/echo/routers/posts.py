"""Posts: create (text + optional image), fetch by id, and serve media.

`GET /media/{path}` streams the object back from whichever `MediaStore`
`settings.media_backend` selects (see media.py) -- local disk by default,
or a shared s3 bucket when horizontally scaled. `safe_key` normalizes the
requested path and rejects anything that could escape the store's
root/prefix before it ever reaches the store -- without that check, `..`
segments or an absolute path in `path` could read arbitrary files (local
disk) or arbitrary objects outside the intended prefix (s3).
"""

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from echo.cache import Cache, get_cache, post_cache_key
from echo.config import Settings, get_settings
from echo.db import get_session
from echo.media import MediaStore, get_media_store, guess_media_type, safe_key, save_upload
from echo.models import Like, Post, User
from echo.schemas import PostPublic
from echo.sessions import (
    SessionStore,
    current_user,
    get_session_store,
    get_user_aware_read_session,
)

router = APIRouter()


def _post_public(post: Post, like_count: int) -> PostPublic:
    image_url = f"/media/{post.image_path}" if post.image_path else None
    return PostPublic(id=post.id, body=post.body, image_url=image_url, like_count=like_count)


async def _like_count(db: AsyncSession, post_id: int) -> int:
    stmt = select(func.count()).select_from(Like).where(Like.post_id == post_id)
    result = await db.execute(stmt)
    return result.scalar_one()


@router.post("/posts", response_model=PostPublic, status_code=status.HTTP_201_CREATED)
async def create_post(
    body: str = Form(..., min_length=1, max_length=1000),
    image: UploadFile | None = File(default=None),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    store: MediaStore = Depends(get_media_store),
    session_store: SessionStore = Depends(get_session_store),
) -> PostPublic:
    image_path = await save_upload(image, settings, store) if image is not None else None

    post = Post(author_id=user.id, body=body, image_path=image_path)
    db.add(post)
    await db.commit()
    await db.refresh(post)

    # Read-your-writes: the author's next read should see this post even
    # if it hasn't reached a lagging replica yet (see sessions.py).
    await session_store.mark_recent_write(user.id)

    # A just-created post can't have any likes yet.
    return _post_public(post, like_count=0)


@router.get("/posts/{post_id}", response_model=PostPublic)
async def get_post(
    post_id: int,
    db: AsyncSession = Depends(get_user_aware_read_session),
    cache: Cache = Depends(get_cache),
    settings: Settings = Depends(get_settings),
) -> PostPublic:
    async def _load_post() -> dict:
        post = await db.get(Post, post_id)
        if post is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="post not found")
        return _post_public(post, like_count=await _like_count(db, post_id)).model_dump()

    # Read-through cache-aside: a warm key skips the database entirely; a
    # miss (or a disabled/failed cache -- see cache.py's fail-open design)
    # falls back to `_load_post`, which is also where a missing post's 404
    # is raised (so a 404 is never itself cached).
    cached = await cache.get_or_set(
        post_cache_key(post_id), _load_post, settings.cache_ttl_seconds
    )
    return PostPublic(**cached)


@router.get("/media/{file_path:path}")
async def get_media(
    file_path: str, store: MediaStore = Depends(get_media_store)
) -> StreamingResponse:
    key = safe_key(file_path)
    stream = await store.open(key)
    return StreamingResponse(stream, media_type=guess_media_type(key))
