"""Feed tests: follow/unfollow and the read-time fan-out-on-read feed.

Authors and their posts are inserted directly via `db_session` (not through
the API) so a test can set up several authors without juggling multiple
authenticated clients -- the follower's session, created via `as_user`, is
the only one driven through the API.

Status codes are a contract: follow -> 204, unfollow -> 204, feed -> 200
(including the empty-following-nobody case, which must not error).
"""

from echo.models import Post, User


async def _make_author(db_session, username: str) -> User:
    author = User(username=username, password_hash="hash")
    db_session.add(author)
    await db_session.flush()
    return author


async def _make_post(db_session, author: User, body: str) -> Post:
    post = Post(author_id=author.id, body=body)
    db_session.add(post)
    await db_session.flush()
    return post


async def test_feed_shows_followed_authors_posts(client, as_user, db_session):
    author = await _make_author(db_session, "author_followed")
    older = await _make_post(db_session, author, "older post")
    newer = await _make_post(db_session, author, "newer post")

    r = await as_user.post(f"/users/{author.id}/follow")
    assert r.status_code == 204

    r = await as_user.get("/feed")
    assert r.status_code == 200
    body = r.json()
    # newest first
    assert [p["id"] for p in body] == [newer.id, older.id]
    assert body[0]["body"] == "newer post"


async def test_feed_excludes_unfollowed(client, as_user, db_session):
    followed = await _make_author(db_session, "author_followed")
    unfollowed = await _make_author(db_session, "author_unfollowed")
    followed_post = await _make_post(db_session, followed, "from followed")
    await _make_post(db_session, unfollowed, "from unfollowed")

    r = await as_user.post(f"/users/{followed.id}/follow")
    assert r.status_code == 204

    r = await as_user.get("/feed")
    assert r.status_code == 200
    body = r.json()
    assert [p["id"] for p in body] == [followed_post.id]


async def test_feed_empty_when_following_nobody_returns_200_empty(client, as_user):
    r = await as_user.get("/feed")
    assert r.status_code == 200
    assert r.json() == []


async def test_unfollow_removes_author_from_feed(client, as_user, db_session):
    author = await _make_author(db_session, "author_unfollow_me")
    await _make_post(db_session, author, "post that should vanish")

    r = await as_user.post(f"/users/{author.id}/follow")
    assert r.status_code == 204

    r = await as_user.delete(f"/users/{author.id}/follow")
    assert r.status_code == 204

    r = await as_user.get("/feed")
    assert r.status_code == 200
    assert r.json() == []


async def test_follow_is_idempotent(client, as_user, db_session):
    author = await _make_author(db_session, "author_double_follow")

    r = await as_user.post(f"/users/{author.id}/follow")
    assert r.status_code == 204

    r = await as_user.post(f"/users/{author.id}/follow")
    assert r.status_code == 204


async def test_follow_requires_auth(client):
    r = await client.post("/users/1/follow")
    assert r.status_code == 401


async def test_follow_missing_user_returns_404(client, as_user):
    r = await as_user.post("/users/999999/follow")
    assert r.status_code == 404
