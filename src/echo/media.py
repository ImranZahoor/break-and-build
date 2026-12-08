"""Media storage, pluggable between local disk and S3-compatible object
storage.

Stage-01 assumption: uploads were validated then written straight to a
directory on the app's own filesystem (`Settings.media_dir`) -- not object
storage, not a CDN. That's invisible to any other instance behind a load
balancer: an image uploaded to one instance 404s when a later request for it
lands on a different instance (see docs/stages/stage-03-findings.md).

The fix is a `MediaStore` interface with two implementations:
`LocalDiskMediaStore` (the stage-01 behavior, kept as the default so the
break stays reproducible for teaching) and `S3MediaStore` (MinIO/S3,
visible to every instance pointed at the same bucket). Which one a running
app uses is picked by `Settings.media_backend` via `make_media_store()`.

Validation -- image content-type (415), size limit via streaming read (413)
-- and key safety both live above the store and apply to both backends
equally: only already-validated bytes and a server-generated key ever reach
`MediaStore.save`, and any externally-supplied key (from a URL path) must
pass `safe_key` before it reaches `MediaStore.open`.
"""

import asyncio
import mimetypes
import posixpath
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Protocol

import boto3
from botocore.client import Config as BotoConfig
from botocore.exceptions import ClientError
from fastapi import HTTPException, Request, UploadFile, status

from echo.config import Settings

# Chunk size used both when reading an incoming upload (to bound memory
# while streaming the size check) and when reading an s3 object back out.
_CHUNK_SIZE = 64 * 1024

# Every s3 key lives under this prefix in the bucket. Keeping the prefix
# fixed and checking that a resolved key never escapes it is the object-key
# analog of the local-disk traversal guard.
_S3_PREFIX = "media"


class MediaStore(Protocol):
    """Key -> bytes store. Keys are server-generated at save time; callers
    must still treat any externally-supplied key as untrusted and run it
    through `safe_key` before calling `open`.
    """

    async def save(self, data: bytes, content_type: str, key: str) -> None: ...

    async def open(self, key: str) -> AsyncIterator[bytes]:
        """Return an async iterator over the object's bytes, or raise 404
        if `key` doesn't exist (or, for s3, resolves outside the bucket
        prefix)."""
        ...


def safe_key(raw: str) -> str:
    """Normalize a client-supplied media key and reject anything that could
    escape the store's root/prefix -- the object-key analog of a
    path-traversal guard. Raises 404 (not 400) so a probing client can't
    distinguish "escaped the root" from "no such key".
    """
    if not raw or raw.startswith("/") or raw.startswith("\\") or "\x00" in raw:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    normalized = posixpath.normpath(raw)
    if normalized in (".", "..") or normalized.startswith("../") or normalized.startswith("/"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return normalized


def _new_key(filename: str | None) -> str:
    suffix = Path(filename or "").suffix
    return f"{uuid.uuid4().hex}{suffix}"


async def validate_upload(file: UploadFile, settings: Settings) -> tuple[bytes, str]:
    """Validate `file` is an image within `settings.max_upload_bytes` and
    return its (data, content_type). Raises 415 if the content-type isn't
    an image, 413 if it exceeds the size limit. Shared by every backend --
    a store only ever receives bytes that already passed this.
    """
    if file.content_type is None or not file.content_type.startswith("image/"):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="file must be an image",
        )

    # Read in bounded chunks and abort as soon as the running total exceeds
    # the limit, so an oversized body is rejected before the whole thing is
    # buffered -- reading the full upload up front would let a client force
    # the server to materialize an arbitrarily large payload before the 413.
    max_bytes = settings.max_upload_bytes
    data = bytearray()
    while chunk := await file.read(_CHUNK_SIZE):
        data.extend(chunk)
        if len(data) > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="file too large",
            )

    return bytes(data), file.content_type


async def save_upload(file: UploadFile, settings: Settings, store: MediaStore) -> str:
    """Validate `file`, save it through `store`, and return its key."""
    data, content_type = await validate_upload(file, settings)
    key = _new_key(file.filename)
    await store.save(data, content_type, key)
    return key


class LocalDiskMediaStore:
    """Stage-01 behavior: files live under `media_dir` on the app's own
    filesystem. Kept as the default backend so the horizontal break stays
    reproducible for teaching.
    """

    def __init__(self, media_dir: Path) -> None:
        self._media_dir = media_dir

    async def save(self, data: bytes, content_type: str, key: str) -> None:
        self._media_dir.mkdir(parents=True, exist_ok=True)
        (self._media_dir / key).write_bytes(data)

    async def open(self, key: str) -> AsyncIterator[bytes]:
        media_dir = self._media_dir.resolve()
        candidate = (media_dir / key).resolve()
        # Defense in depth: `key` should already have passed `safe_key`,
        # but re-check here too, same as the stage-01 traversal guard did.
        if not candidate.is_relative_to(media_dir) or not candidate.is_file():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

        # Both the open and each read are blocking filesystem calls, so run
        # them in a thread the same way S3MediaStore.open runs its socket
        # reads in a thread -- otherwise a slow local disk blocks the event
        # loop for every other request while this one streams.
        f = await asyncio.to_thread(candidate.open, "rb")

        async def _iter() -> AsyncIterator[bytes]:
            try:
                while chunk := await asyncio.to_thread(f.read, _CHUNK_SIZE):
                    yield chunk
            finally:
                f.close()

        return _iter()


class S3MediaStore:
    """Files live as objects in an S3-compatible bucket (MinIO in compose),
    visible to every instance pointed at the same bucket -- the fix for the
    stage-01 local-disk break. Uses a synchronous boto3 client run in a
    threadpool rather than an async client, to keep the dependency surface
    small and because this app's upload sizes are small enough that the
    thread-hop cost doesn't matter.
    """

    def __init__(
        self,
        *,
        endpoint_url: str | None,
        bucket: str,
        access_key: str,
        secret_key: str,
        region: str,
    ) -> None:
        self._bucket = bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=BotoConfig(signature_version="s3v4"),
        )
        self._ensure_bucket()

    def _ensure_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except ClientError:
            # The bucket is missing, create it. Two app instances starting
            # at once both see it missing and both try to create it (see
            # docs/stages/stage-03-findings.md "after" section): the loser
            # of that race gets BucketAlreadyOwnedByYou / BucketAlreadyExists,
            # which is a success for our purposes, not an error. Swallow it;
            # re-raise anything else.
            try:
                self._client.create_bucket(Bucket=self._bucket)
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code")
                if code not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                    raise

    def _full_key(self, key: str) -> str:
        full_key = f"{_S3_PREFIX}/{key}"
        # `key` should already have passed `safe_key`, but normalize and
        # re-check here too: this is the only thing standing between a
        # crafted key and an object outside our prefix (s3 keys are flat
        # strings, so there's no filesystem-level guard to fall back on).
        normalized = posixpath.normpath(full_key)
        if not (normalized == _S3_PREFIX or normalized.startswith(f"{_S3_PREFIX}/")):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        return normalized

    async def save(self, data: bytes, content_type: str, key: str) -> None:
        await asyncio.to_thread(
            self._client.put_object,
            Bucket=self._bucket,
            Key=self._full_key(key),
            Body=data,
            ContentType=content_type,
        )

    async def open(self, key: str) -> AsyncIterator[bytes]:
        full_key = self._full_key(key)

        try:
            response = await asyncio.to_thread(
                self._client.get_object, Bucket=self._bucket, Key=full_key
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code in ("NoSuchKey", "404"):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc
            raise

        body = response["Body"]

        async def _iter() -> AsyncIterator[bytes]:
            try:
                while chunk := await asyncio.to_thread(body.read, _CHUNK_SIZE):
                    yield chunk
            finally:
                body.close()

        return _iter()


def make_media_store(settings: Settings) -> MediaStore:
    """Build the MediaStore the given settings select."""
    if settings.media_backend == "s3":
        return S3MediaStore(
            endpoint_url=settings.s3_endpoint_url,
            bucket=settings.s3_bucket,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            region=settings.s3_region,
        )
    return LocalDiskMediaStore(settings.media_dir)


def guess_media_type(key: str) -> str:
    content_type, _ = mimetypes.guess_type(key)
    return content_type or "application/octet-stream"


def get_media_store(request: Request) -> MediaStore:
    return request.app.state.media_store
