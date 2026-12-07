"""Posts tests: create with/without an image, upload validation, media serving.

Status codes are a contract: non-image upload -> 415, oversized upload -> 413,
missing post -> 404, unauthenticated create -> 401. Media lives on local disk
(stage-01 assumption, see media.py); a path-traversal attempt against
GET /media/{path} must not escape `media_dir`.
"""

import io

from echo.config import get_settings


async def test_create_post_with_image(client, as_user):
    image_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 100
    files = {"image": ("photo.png", io.BytesIO(image_bytes), "image/png")}

    r = await as_user.post("/posts", data={"body": "hello with image"}, files=files)
    assert r.status_code == 201
    body = r.json()
    assert body["body"] == "hello with image"
    assert "id" in body
    assert body["image_url"] is not None

    media = await as_user.get(body["image_url"])
    assert media.status_code == 200
    assert media.content == image_bytes


async def test_create_post_text_only(client, as_user):
    r = await as_user.post("/posts", data={"body": "just text"})
    assert r.status_code == 201
    body = r.json()
    assert body["body"] == "just text"
    assert body["image_url"] is None


async def test_reject_non_image_upload_415(client, as_user):
    files = {"image": ("notes.txt", io.BytesIO(b"not an image"), "text/plain")}

    r = await as_user.post("/posts", data={"body": "bad upload"}, files=files)
    assert r.status_code == 415


async def test_reject_oversized_upload_413(client, as_user):
    # Pinned to the real configured limit so this stays correct if it changes.
    oversized = b"0" * (get_settings().max_upload_bytes + 1)
    files = {"image": ("big.png", io.BytesIO(oversized), "image/png")}

    r = await as_user.post("/posts", data={"body": "too big"}, files=files)
    assert r.status_code == 413


async def test_create_post_overlong_body_returns_422(client, as_user):
    r = await as_user.post("/posts", data={"body": "x" * 1001})
    assert r.status_code == 422


async def test_create_post_requires_auth(client):
    r = await client.post("/posts", data={"body": "no auth"})
    assert r.status_code == 401


async def test_get_post_returns_200(client, as_user):
    r = await as_user.post("/posts", data={"body": "fetch me"})
    post_id = r.json()["id"]

    r = await as_user.get(f"/posts/{post_id}")
    assert r.status_code == 200
    assert r.json()["body"] == "fetch me"


async def test_get_post_missing_returns_404(client, as_user):
    r = await as_user.get("/posts/999999")
    assert r.status_code == 404


async def test_media_rejects_path_traversal(client, as_user, tmp_path):
    secret = tmp_path.parent / "secret.txt"
    secret.write_text("top secret")

    r = await as_user.get("/media/..%2Fsecret.txt")
    assert r.status_code in (400, 404)
