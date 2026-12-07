"""Local-disk media storage.

Deliberate stage-01 assumption: uploads are validated and written straight to
a local directory (`Settings.media_dir`) on the app's own filesystem -- not
object storage, not S3, not a CDN. A later horizontal-scaling module can swap
this out behind the same `save_upload` interface.
"""

import uuid
from pathlib import Path

from fastapi import HTTPException, UploadFile, status

from echo.config import Settings


async def save_upload(file: UploadFile, settings: Settings) -> str:
    """Validate `file` is an image within `settings.max_upload_bytes`, write
    it under `settings.media_dir`, and return a relative `image_path`.

    Raises 415 if the content-type isn't an image, 413 if it exceeds the
    size limit.
    """
    if file.content_type is None or not file.content_type.startswith("image/"):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="file must be an image",
        )

    data = await file.read()
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="file too large",
        )

    media_dir = settings.media_dir
    media_dir.mkdir(parents=True, exist_ok=True)

    suffix = Path(file.filename or "").suffix
    name = f"{uuid.uuid4().hex}{suffix}"
    (media_dir / name).write_bytes(data)

    return name
