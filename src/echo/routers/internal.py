"""Internal, service-to-service endpoints.

`POST /internal/posts:batch` is what the (future) feed-svc calls to turn a
list of post ids into full post objects (it doesn't have its own copy of
the posts table). Deliberately NOT behind any auth dependency -- this is
an internal route, only ever called service-to-service; a real deployment
would keep it off the public network entirely (network isolation), not
rely on application-level auth here.
"""

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from echo.db import get_session
from echo.models import Post
from echo.schemas import FeedPost, PostBatchRequest

router = APIRouter()


# Duplicated from social.py's _feed_post rather than imported/shared: it's
# three lines, and posts-core and feed-svc are meant to become independent
# services -- importing social.py here would recreate the coupling this
# split is trying to remove.
def _feed_post(post: Post) -> FeedPost:
    image_url = f"/media/{post.image_path}" if post.image_path else None
    return FeedPost(id=post.id, author_id=post.author_id, body=post.body, image_url=image_url)


@router.post("/internal/posts:batch", response_model=list[FeedPost])
async def batch_posts(
    body: PostBatchRequest, db: AsyncSession = Depends(get_session)
) -> list[FeedPost]:
    if not body.ids:
        return []

    result = await db.execute(select(Post).where(Post.id.in_(body.ids)))
    return [_feed_post(post) for post in result.scalars().all()]
