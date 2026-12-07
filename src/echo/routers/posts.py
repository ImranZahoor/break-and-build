"""Posts: create (text + optional image), fetch by id, and serve media.

`GET /media/{path}` reads straight from `media_dir` on local disk (see
media.py for the stage-01 assumption this rests on). It resolves the
requested path and checks it stays inside `media_dir` before serving --
without that check, `..` segments or an absolute path in `path` could read
arbitrary files off the server's filesystem.
"""

from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from echo.config import Settings, get_settings
from echo.db import get_session
from echo.media import save_upload
from echo.models import Like, Post, User
from echo.schemas import PostPublic
from echo.sessions import current_user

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
) -> PostPublic:
    image_path = await save_upload(image, settings) if image is not None else None

    post = Post(author_id=user.id, body=body, image_path=image_path)
    db.add(post)
    await db.commit()
    await db.refresh(post)

    # A just-created post can't have any likes yet.
    return _post_public(post, like_count=0)


@router.get("/posts/{post_id}", response_model=PostPublic)
async def get_post(post_id: int, db: AsyncSession = Depends(get_session)) -> PostPublic:
    post = await db.get(Post, post_id)
    if post is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="post not found")
    return _post_public(post, like_count=await _like_count(db, post_id))


@router.get("/media/{file_path:path}")
async def get_media(file_path: str, settings: Settings = Depends(get_settings)) -> FileResponse:
    media_dir = settings.media_dir.resolve()

    requested = Path(file_path)
    if requested.is_absolute():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    candidate = (media_dir / requested).resolve()
    if not candidate.is_relative_to(media_dir) or not candidate.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return FileResponse(candidate)
