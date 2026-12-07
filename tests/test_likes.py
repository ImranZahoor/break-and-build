"""Likes tests: idempotent like/unlike and the like_count surfaced on GET /posts/{id}.

Status codes are a contract: like -> 204, unlike -> 204, missing post -> 404,
unauthenticated like -> 401. Idempotency comes from the Like composite PK
(user_id, post_id): liking the same post twice must not double-count.
"""

from echo.models import Like, Post, User


async def test_new_post_has_zero_like_count(client, as_user):
    r = await as_user.post("/posts", data={"body": "fresh"})
    assert r.status_code == 201
    assert r.json()["like_count"] == 0


async def test_like_is_idempotent_count_stays_one(client, as_user):
    r = await as_user.post("/posts", data={"body": "like me"})
    post_id = r.json()["id"]

    r = await as_user.post(f"/posts/{post_id}/like")
    assert r.status_code == 204

    r = await as_user.post(f"/posts/{post_id}/like")
    assert r.status_code == 204

    r = await as_user.get(f"/posts/{post_id}")
    assert r.status_code == 200
    assert r.json()["like_count"] == 1


async def test_unlike_decrements(client, as_user):
    r = await as_user.post("/posts", data={"body": "unlike me"})
    post_id = r.json()["id"]

    r = await as_user.post(f"/posts/{post_id}/like")
    assert r.status_code == 204

    r = await as_user.delete(f"/posts/{post_id}/like")
    assert r.status_code == 204

    r = await as_user.get(f"/posts/{post_id}")
    assert r.status_code == 200
    assert r.json()["like_count"] == 0


async def test_unlike_without_liking_is_noop(client, as_user):
    r = await as_user.post("/posts", data={"body": "never liked"})
    post_id = r.json()["id"]

    r = await as_user.delete(f"/posts/{post_id}/like")
    assert r.status_code == 204

    r = await as_user.get(f"/posts/{post_id}")
    assert r.json()["like_count"] == 0


async def test_like_missing_post_returns_404(client, as_user):
    r = await as_user.post("/posts/999999/like")
    assert r.status_code == 404


async def test_like_requires_auth(client, db_session):
    author = User(username="post_author_noauth", password_hash="hash")
    db_session.add(author)
    await db_session.flush()
    post = Post(author_id=author.id, body="needs auth to like")
    db_session.add(post)
    await db_session.flush()

    r = await client.post(f"/posts/{post.id}/like")
    assert r.status_code == 401


async def test_multiple_users_like_count_sums(client, as_user, db_session):
    r = await as_user.post("/posts", data={"body": "popular post"})
    post_id = r.json()["id"]

    r = await as_user.post(f"/posts/{post_id}/like")
    assert r.status_code == 204

    other = User(username="other_liker", password_hash="hash")
    db_session.add(other)
    await db_session.flush()
    db_session.add(Like(user_id=other.id, post_id=post_id))
    await db_session.commit()

    r = await as_user.get(f"/posts/{post_id}")
    assert r.json()["like_count"] == 2
