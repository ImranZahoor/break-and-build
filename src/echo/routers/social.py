"""Follows, likes, and the feed.

The feed is deliberately the naive fan-out-on-read query: a join over the
follow graph run at request time. It is the stage-01 baseline; later
modules trade it for fan-out-on-write or caching. Do not add either here.

Likes use the same insert-then-catch-IntegrityError pattern as follows:
the composite PK on `Like` (user_id, post_id) is what makes a repeat like
a no-op instead of a race between a check and an insert.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from echo.cache import Cache, get_cache, post_cache_key
from echo.db import get_session
from echo.models import Follow, Like, Post, User
from echo.schemas import FeedPost
from echo.sessions import (
    SessionStore,
    current_user,
    current_user_read,
    get_session_store,
    get_user_aware_read_session,
)

router = APIRouter()


@router.post("/users/{user_id}/follow", status_code=status.HTTP_204_NO_CONTENT)
async def follow_user(
    user_id: int,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    store: SessionStore = Depends(get_session_store),
) -> None:
    target = await db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")

    follower_id = user.id
    db.add(Follow(follower_id=follower_id, followee_id=user_id))
    try:
        await db.commit()
    except IntegrityError:
        # Already following -- composite PK makes this idempotent, not an error.
        # (db.rollback() expires ORM attributes, so `follower_id` was
        # captured above rather than read off `user` again below.)
        await db.rollback()

    # Read-your-writes: the follower's next feed read should see the new
    # followee's posts even if the follow edge hasn't reached a lagging
    # replica yet (see sessions.py).
    await store.mark_recent_write(follower_id)


@router.delete("/users/{user_id}/follow", status_code=status.HTTP_204_NO_CONTENT)
async def unfollow_user(
    user_id: int,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    store: SessionStore = Depends(get_session_store),
) -> None:
    follow = await db.get(Follow, (user.id, user_id))
    if follow is not None:
        await db.delete(follow)
        await db.commit()
        # Read-your-writes: the follower's next feed read should reflect
        # the removed follow edge even if it hasn't reached a lagging
        # replica yet (see sessions.py).
        await store.mark_recent_write(user.id)


@router.post("/posts/{post_id}/like", status_code=status.HTTP_204_NO_CONTENT)
async def like_post(
    post_id: int,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    store: SessionStore = Depends(get_session_store),
    cache: Cache = Depends(get_cache),
) -> None:
    post = await db.get(Post, post_id)
    if post is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="post not found")

    liker_id = user.id
    db.add(Like(user_id=liker_id, post_id=post_id))
    try:
        await db.commit()
    except IntegrityError:
        # Already liked -- composite PK makes this idempotent, not an error.
        # (db.rollback() expires ORM attributes, so `liker_id` was captured
        # above rather than read off `user` again below.)
        await db.rollback()
    else:
        # The post's like_count (returned by GET /posts/{id}) just changed --
        # drop the cached entry so the next read reflects it instead of a
        # stale count (see cache.py). Only on the success path: the
        # already-liked no-op above didn't change the count, so there's
        # nothing to invalidate.
        await cache.invalidate(post_cache_key(post_id))

    # Read-your-writes: the liker's next read of this post should see
    # their own like even if it hasn't reached a lagging replica yet
    # (see sessions.py).
    await store.mark_recent_write(liker_id)


@router.delete("/posts/{post_id}/like", status_code=status.HTTP_204_NO_CONTENT)
async def unlike_post(
    post_id: int,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    store: SessionStore = Depends(get_session_store),
    cache: Cache = Depends(get_cache),
) -> None:
    like = await db.get(Like, (user.id, post_id))
    if like is not None:
        await db.delete(like)
        await db.commit()
        # Read-your-writes: the unliker's next read of this post should
        # reflect the removed like even if it hasn't reached a lagging
        # replica yet (see sessions.py).
        await store.mark_recent_write(user.id)
        # The post's like_count just changed -- drop the cached entry (see
        # cache.py) so the next read reflects it instead of a stale count.
        await cache.invalidate(post_cache_key(post_id))


def _feed_post(post: Post) -> FeedPost:
    image_url = f"/media/{post.image_path}" if post.image_path else None
    return FeedPost(id=post.id, author_id=post.author_id, body=post.body, image_url=image_url)


@router.get("/feed", response_model=list[FeedPost])
async def get_feed(
    limit: int = Query(default=20, ge=1, le=100),
    cursor: int | None = Query(default=None),
    user: User = Depends(current_user_read),
    db: AsyncSession = Depends(get_user_aware_read_session),
) -> list[FeedPost]:
    # Fan-out-on-read: join the follow graph against posts at request time.
    stmt = (
        select(Post)
        .join(Follow, Follow.followee_id == Post.author_id)
        .where(Follow.follower_id == user.id)
        .order_by(Post.created_at.desc(), Post.id.desc())
        .limit(limit)
    )
    if cursor is not None:
        stmt = stmt.where(Post.id < cursor)

    result = await db.execute(stmt)
    return [_feed_post(post) for post in result.scalars().all()]
