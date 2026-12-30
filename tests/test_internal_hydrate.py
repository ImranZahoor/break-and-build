"""Internal bulk post hydrate tests: POST /internal/posts:batch.

This is the posts-core endpoint the (future) feed service calls to turn a
list of post ids into full post objects. No auth on this route -- it's
internal, service-to-service (see internal.py). Missing ids are simply
absent from the response; an empty id list returns an empty list.
"""

import io


async def test_batch_hydrate_returns_matching_posts_and_skips_missing(client, as_user):
    image_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 100
    files = {"image": ("photo.png", io.BytesIO(image_bytes), "image/png")}
    r = await as_user.post("/posts", data={"body": "with image"}, files=files)
    assert r.status_code == 201
    with_image = r.json()

    r = await as_user.post("/posts", data={"body": "no image"})
    assert r.status_code == 201
    no_image = r.json()

    r = await client.post(
        "/internal/posts:batch",
        json={"ids": [with_image["id"], no_image["id"], 999999]},
    )
    assert r.status_code == 200
    body = r.json()
    assert len(body) == 2

    by_id = {p["id"]: p for p in body}
    assert set(by_id) == {with_image["id"], no_image["id"]}
    assert by_id[with_image["id"]]["body"] == "with image"
    assert by_id[with_image["id"]]["image_url"] == with_image["image_url"]
    assert by_id[no_image["id"]]["body"] == "no image"
    assert by_id[no_image["id"]]["image_url"] is None


async def test_batch_hydrate_empty_ids_returns_empty_list(client):
    r = await client.post("/internal/posts:batch", json={"ids": []})
    assert r.status_code == 200
    assert r.json() == []
