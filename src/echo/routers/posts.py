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

from echo.cache import Cache, NotFound, get_cache, post_cache_key
from echo.config import Settings, get_settings
from echo.db import get_session
from echo.media import MediaStore, get_media_store, guess_media_type, safe_key, save_upload
from echo.models import Like, Outbox, Post, User
from echo.queue import FANOUT_STREAM
from echo.schemas import PostPublic
from echo.sessions import (
    SessionStore,
    current_user,
    get_session_store,
    get_user_aware_read_session,
)
from echo.sharding import ShardRouter, get_shard_router

router = APIRouter()


def _post_public(post: Post, like_count: int) -> PostPublic:
    image_url = f"/media/{post.image_path}" if post.image_path else None
    return PostPublic(id=post.id, body=post.body, image_url=image_url, like_count=like_count)


async def _like_count(db: AsyncSession, post_id: int) -> int:
    stmt = select(func.count()).select_from(Like).where(Like.post_id == post_id)
    result = await db.execute(stmt)
    return result.scalar_one()


async def _write_post(
    db: AsyncSession,
    *,
    author_id: int,
    body: str,
    image_path: str | None,
    settings: Settings,
) -> Post:
    """The stage-04c outbox write sequence, unchanged, against whichever
    session `create_post` hands it -- the injected primary session
    (unsharded) or a session opened on the author's shard (sharded). Both
    callers run this exact sequence so the two paths stay identical."""
    post = Post(author_id=author_id, body=body, image_path=image_path)
    db.add(post)
    # Flush (not commit) to assign post.id/created_at -- the outbox row
    # below needs post.id, and must land in the SAME transaction as the
    # post itself (see models.py's Outbox, worker.py's relay_outbox):
    # writing the fanout event straight to Redis here, as a second
    # operation after the post's own commit, is exactly the dual-write
    # this outbox avoids -- a crash between the two would leave the post
    # committed with no fanout event, or vice versa.
    await db.flush()

    # Fan-out-on-write, pluggable and off by default (see queue.py,
    # timeline.py, worker.py): instead of enqueueing a job directly, write
    # it into the outbox in this same transaction. A separate relay
    # (worker.relay_outbox) publishes unsent outbox rows to the stream
    # once this transaction has actually committed. Off (the default),
    # no outbox row is written and GET /feed stays the stage-01
    # read-time join -- unchanged. In sharded mode, this outbox row lands
    # on the author's shard in the same transaction as the post itself --
    # fanout-on-write and sharding are independent toggles, and composing
    # them across shards is out of scope here.
    if settings.fanout_enabled:
        db.add(
            Outbox(
                topic=FANOUT_STREAM,
                payload={
                    "post_id": post.id,
                    "author_id": author_id,
                    "created_at": post.created_at.isoformat(),
                },
            )
        )

    await db.commit()
    await db.refresh(post)
    return post


@router.post("/posts", response_model=PostPublic, status_code=status.HTTP_201_CREATED)
async def create_post(
    body: str = Form(..., min_length=1, max_length=1000),
    image: UploadFile | None = File(default=None),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    store: MediaStore = Depends(get_media_store),
    session_store: SessionStore = Depends(get_session_store),
    router: ShardRouter = Depends(get_shard_router),
) -> PostPublic:
    image_path = await save_upload(image, settings, store) if image is not None else None

    # Unsharded (router.shard_count == 1, the default) keeps using the
    # injected `db` exactly as before stage-04e -- this is what keeps
    # conftest.py's `client` fixture's get_session override (and every
    # pre-4e route/test) working unchanged. Only once the router is
    # actually sharded does the write move to a session opened on the
    # author's own shard.
    if router.shard_count == 1:
        post = await _write_post(
            db, author_id=user.id, body=body, image_path=image_path, settings=settings
        )
    else:
        async with router.sessionmaker_for(user.id)() as sdb:
            post = await _write_post(
                sdb, author_id=user.id, body=body, image_path=image_path, settings=settings
            )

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
    router: ShardRouter = Depends(get_shard_router),
) -> PostPublic:
    async def _load_post() -> dict:
        # Unsharded (the default): unchanged, reads via the injected
        # read-your-writes-aware session.
        if router.shard_count == 1:
            post = await db.get(Post, post_id)
            if post is None:
                # Signals "no value for this key" to the cache layer --
                # see cache.py's NotFound and negative caching. Translated
                # back to a 404 below, whether this came from a fresh
                # database miss or a cached negative entry.
                raise NotFound()
            return _post_public(post, like_count=await _like_count(db, post_id)).model_dump()

        # Sharded: a post id alone doesn't reveal which shard its author
        # lives on (unlike create_post, which has the author's id in
        # hand), so scatter across every shard and return the first hit.
        # A production system would encode the shard in the id, or keep a
        # post_id -> shard lookup, instead of fanning out on every read.
        for sessionmaker in router.all_sessionmakers():
            async with sessionmaker() as sdb:
                post = await sdb.get(Post, post_id)
                if post is not None:
                    return _post_public(
                        post, like_count=await _like_count(sdb, post_id)
                    ).model_dump()
        raise NotFound()

    # Read-through cache-aside: a warm key skips the database entirely; a
    # miss (or a disabled/failed cache -- see cache.py's fail-open design)
    # falls back to `_load_post`. A missing post is cached too (negative
    # caching, short TTL): repeated requests for the same missing id are
    # served NotFound without hitting the database again, bounded by
    # cache_negative_ttl_seconds so a key that later becomes real isn't
    # masked for long.
    try:
        cached = await cache.get_or_set(
            post_cache_key(post_id),
            _load_post,
            settings.cache_ttl_seconds,
            negative_ttl=settings.cache_negative_ttl_seconds,
        )
    except NotFound:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="post not found"
        ) from None
    return PostPublic(**cached)


@router.get("/media/{file_path:path}")
async def get_media(
    file_path: str, store: MediaStore = Depends(get_media_store)
) -> StreamingResponse:
    key = safe_key(file_path)
    stream = await store.open(key)
    return StreamingResponse(stream, media_type=guess_media_type(key))
