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

from echo.db import get_session
from echo.models import Follow, Like, Post, User
from echo.schemas import FeedPost
from echo.sessions import current_user, current_user_read, get_user_aware_read_session

router = APIRouter()


@router.post("/users/{user_id}/follow", status_code=status.HTTP_204_NO_CONTENT)
async def follow_user(
    user_id: int,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> None:
    target = await db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")

    db.add(Follow(follower_id=user.id, followee_id=user_id))
    try:
        await db.commit()
    except IntegrityError:
        # Already following -- composite PK makes this idempotent, not an error.
        await db.rollback()


@router.delete("/users/{user_id}/follow", status_code=status.HTTP_204_NO_CONTENT)
async def unfollow_user(
    user_id: int,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> None:
    follow = await db.get(Follow, (user.id, user_id))
    if follow is not None:
        await db.delete(follow)
        await db.commit()


@router.post("/posts/{post_id}/like", status_code=status.HTTP_204_NO_CONTENT)
async def like_post(
    post_id: int,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> None:
    post = await db.get(Post, post_id)
    if post is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="post not found")

    db.add(Like(user_id=user.id, post_id=post_id))
    try:
        await db.commit()
    except IntegrityError:
        # Already liked -- composite PK makes this idempotent, not an error.
        await db.rollback()


@router.delete("/posts/{post_id}/like", status_code=status.HTTP_204_NO_CONTENT)
async def unlike_post(
    post_id: int,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> None:
    like = await db.get(Like, (user.id, post_id))
    if like is not None:
        await db.delete(like)
        await db.commit()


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
