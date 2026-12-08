"""Media backend tests: the s3 (MinIO/S3-compatible) store and its parity
with local disk.

Stage-01 wrote uploads straight to the app's own local disk, invisible to
any other instance behind a load balancer. The fix is a MediaStore interface
with a LocalDiskMediaStore (default, kept so the break stays reproducible)
and an S3MediaStore (shared by every instance). moto mocks S3 in-process, so
these tests never require a running MinIO.

Validation (image type -> 415, size -> 413, key safety) lives above the
store and must hold for both backends; these tests exercise it against the
s3 backend specifically, since test_posts.py already covers the local
default.
"""

import io

import pytest
from moto import mock_aws
from pydantic import ValidationError

from echo.config import Settings, get_settings
from echo.db import get_session
from echo.main import create_app
from echo.media import make_media_store

S3_SETTINGS_OVERRIDES = {
    "media_backend": "s3",
    "s3_endpoint_url": None,
    "s3_bucket": "echo-media-test",
    "s3_access_key": "testing",
    "s3_secret_key": "testing",
    "s3_region": "us-east-1",
}


@pytest.fixture
def s3_app(db_session):
    """An app wired to an s3-backed MediaStore against a moto-mocked S3.

    moto must be active before `make_media_store` touches boto3 (it creates
    the client and ensures the bucket exists), so the mock wraps both the
    store construction and every request made through this app.
    """
    with mock_aws():
        app = create_app()

        async def _get_session_override():
            yield db_session

        s3_settings = get_settings().model_copy(update=S3_SETTINGS_OVERRIDES)

        def _get_settings_override():
            return s3_settings

        app.dependency_overrides[get_session] = _get_session_override
        app.dependency_overrides[get_settings] = _get_settings_override
        app.state.media_store = make_media_store(s3_settings)

        yield app


@pytest.fixture
async def s3_client(s3_app):
    from httpx import ASGITransport, AsyncClient

    transport = ASGITransport(app=s3_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


@pytest.fixture
async def s3_as_user(s3_client):
    import uuid

    username = f"user_{uuid.uuid4().hex[:12]}"
    password = "secret123"

    r = await s3_client.post("/auth/signup", json={"username": username, "password": password})
    assert r.status_code == 201

    r = await s3_client.post("/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200

    return s3_client


async def test_s3_media_uploaded_then_retrievable(s3_as_user):
    image_bytes = b"\x89PNG\r\n\x1a\n" + b"s3-bytes" * 50
    files = {"image": ("photo.png", io.BytesIO(image_bytes), "image/png")}

    r = await s3_as_user.post("/posts", data={"body": "via s3"}, files=files)
    assert r.status_code == 201
    image_url = r.json()["image_url"]
    assert image_url is not None
    key = image_url.removeprefix("/media/")

    # Prove cross-instance visibility for real: construct a second,
    # independently wired S3MediaStore (its own boto3 client) against the
    # same bucket, mirroring how test_sessions_backend.py proves the redis
    # backend works across two separate RedisSessionStore instances. A
    # different app instance behind the load balancer would do exactly
    # this, so retrieval must not go back through the uploading instance's
    # own store.
    second_store = make_media_store(get_settings().model_copy(update=S3_SETTINGS_OVERRIDES))
    stream = await second_store.open(key)
    retrieved = b"".join([chunk async for chunk in stream])
    assert retrieved == image_bytes


async def test_s3_backend_rejects_non_image_415_and_oversized_413(s3_as_user):
    files = {"image": ("notes.txt", io.BytesIO(b"not an image"), "text/plain")}
    r = await s3_as_user.post("/posts", data={"body": "bad upload"}, files=files)
    assert r.status_code == 415

    oversized = b"0" * (get_settings().max_upload_bytes + 1)
    files = {"image": ("big.png", io.BytesIO(oversized), "image/png")}
    r = await s3_as_user.post("/posts", data={"body": "too big"}, files=files)
    assert r.status_code == 413


async def test_media_key_cannot_escape_bucket_prefix(s3_as_user):
    r = await s3_as_user.get("/media/..%2F..%2Fsecret.txt")
    assert r.status_code in (400, 404)


def test_unknown_media_backend_rejected():
    with pytest.raises(ValidationError):
        Settings(
            database_url="postgresql+asyncpg://echo:echo@localhost:5442/echo",
            media_backend="bogus",
        )
