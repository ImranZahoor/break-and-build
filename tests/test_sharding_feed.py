"""Stage-04e task 3: the sharded feed's scatter-gather read.

Once users/posts are split across shards, the stage-01 `Post JOIN Follow`
can't run as one query -- `Follow` rows live on the follower's shard,
`Post` rows live on the author's shard, and a SQL join can't span two
separate databases. `_scatter_gather_feed` is the read-time fallback:
read the follower's followee ids off their own shard, then ask every
shard for its matching posts and merge in Python.

Both tests use the `shards` fixture (three disposable, COMMITTED Postgres
schemas -- see conftest.py), so sessions opened from different shards'
sessionmakers are genuinely separate connections.

FK wrinkle: `Follow.followee_id` is a FK to `users.id`, enforced within a
single schema (each shard here is a schema on the same Postgres instance).
So U's shard needs a `User` row for each followee id too, even though
each followee's "real" row also lives on its own shard -- that's a
same-physical-Postgres test artifact, not something a real separate-
database deployment would need (there, the FK wouldn't -- couldn't --
span shards at all).
"""

from datetime import datetime

from sqlalchemy import select

from echo.models import Follow, Post, User
from echo.routers.social import _scatter_gather_feed


def _ids_on_distinct_shards(router, count: int) -> list[int]:
    """`count` distinct ids, each hashing to a distinct shard index 0..count-1,
    in shard-index order (ids[i] hashes to shard i). Requires
    `router.shard_count >= count`."""
    assert router.shard_count >= count
    ids: list[int] = []
    for target_index in range(count):
        candidate = next(
            k
            for k in range(1, 100_000)
            if router.shard_index_for(k) == target_index and k not in ids
        )
        ids.append(candidate)
    return ids


def _id_on_shard(router, target_index: int, exclude: list[int]) -> int:
    """A single id hashing to `target_index`, distinct from `exclude`."""
    return next(
        k
        for k in range(1, 100_000)
        if router.shard_index_for(k) == target_index and k not in exclude
    )


async def _seed_author_with_posts(
    sessionmaker, author_id: int, username: str, posts: list[tuple[str, datetime]]
) -> list[int]:
    """Create `author_id`'s User row and its posts (body, created_at) on
    the shard owned by `sessionmaker`. Returns the created post ids."""
    async with sessionmaker() as sdb:
        sdb.add(User(id=author_id, username=username, password_hash="x"))
        await sdb.flush()
        post_ids = []
        for body, created_at in posts:
            post = Post(author_id=author_id, body=body, created_at=created_at)
            sdb.add(post)
            await sdb.flush()
            post_ids.append(post.id)
        await sdb.commit()
        return post_ids


async def _seed_follower(
    sessionmaker, follower_id: int, follower_username: str, followee_ids: list[int]
) -> None:
    """Create U's own User row plus a placeholder User row for each
    followee that isn't already on this shard (FK requirement, see module
    docstring -- note U's own shard can coincide with one of the
    followees' home shards, since there are more followees than shards in
    these tests) and the Follow rows, all on U's own shard."""
    async with sessionmaker() as sdb:
        sdb.add(User(id=follower_id, username=follower_username, password_hash="x"))
        for followee_id in followee_ids:
            if await sdb.get(User, followee_id) is None:
                sdb.add(
                    User(
                        id=followee_id,
                        username=f"placeholder_{followee_id}",
                        password_hash="x",
                    )
                )
        await sdb.flush()
        for followee_id in followee_ids:
            sdb.add(Follow(follower_id=follower_id, followee_id=followee_id))
        await sdb.commit()


async def test_scatter_gather_feed_returns_followees_posts_across_shards(shards):
    router, _schemas = shards

    a, b, c = _ids_on_distinct_shards(router, 3)
    u = _id_on_shard(router, 0, exclude=[a, b, c])
    sessionmakers = router.all_sessionmakers()

    a_posts = await _seed_author_with_posts(
        sessionmakers[router.shard_index_for(a)],
        a,
        "author_a",
        [
            ("a1", datetime(2024, 1, 1, 0, 6)),
            ("a2", datetime(2024, 1, 1, 0, 3)),
        ],
    )
    b_posts = await _seed_author_with_posts(
        sessionmakers[router.shard_index_for(b)],
        b,
        "author_b",
        [
            ("b1", datetime(2024, 1, 1, 0, 5)),
            ("b2", datetime(2024, 1, 1, 0, 2)),
        ],
    )
    c_posts = await _seed_author_with_posts(
        sessionmakers[router.shard_index_for(c)],
        c,
        "author_c",
        [
            ("c1", datetime(2024, 1, 1, 0, 4)),
            ("c2", datetime(2024, 1, 1, 0, 1)),
        ],
    )

    await _seed_follower(
        sessionmakers[router.shard_index_for(u)], u, "follower_u", [a, b, c]
    )

    expected_order = [a_posts[0], b_posts[0], c_posts[0], a_posts[1], b_posts[1], c_posts[1]]

    feed = await _scatter_gather_feed(router, u, limit=20, cursor=None)
    assert [p.id for p in feed] == expected_order

    # limit truncates the globally-sorted, merged result, not just one
    # shard's slice.
    limited = await _scatter_gather_feed(router, u, limit=4, cursor=None)
    assert [p.id for p in limited] == expected_order[:4]


async def test_scatter_gather_matches_single_db_join(shards, pg_schema):
    router, _schemas = shards

    a, b, c = _ids_on_distinct_shards(router, 3)
    u = _id_on_shard(router, 0, exclude=[a, b, c])
    sessionmakers = router.all_sessionmakers()

    posts_spec = {
        a: [("a1", datetime(2024, 6, 1, 0, 6)), ("a2", datetime(2024, 6, 1, 0, 3))],
        b: [("b1", datetime(2024, 6, 1, 0, 5)), ("b2", datetime(2024, 6, 1, 0, 2))],
        c: [("c1", datetime(2024, 6, 1, 0, 4)), ("c2", datetime(2024, 6, 1, 0, 1))],
    }

    # (a) spread across the three shards, as above.
    for author_id, posts in posts_spec.items():
        await _seed_author_with_posts(
            sessionmakers[router.shard_index_for(author_id)],
            author_id,
            f"author_{author_id}",
            posts,
        )
    await _seed_follower(
        sessionmakers[router.shard_index_for(u)], u, "follower_u", [a, b, c]
    )

    # (b) the same logical rows, all in one schema.
    async with pg_schema() as sdb:
        sdb.add(User(id=u, username="follower_u_single", password_hash="x"))
        for author_id, posts in posts_spec.items():
            sdb.add(User(id=author_id, username=f"author_{author_id}_single", password_hash="x"))
        await sdb.flush()
        for author_id, posts in posts_spec.items():
            for body, created_at in posts:
                sdb.add(Post(author_id=author_id, body=body, created_at=created_at))
        for author_id in posts_spec:
            sdb.add(Follow(follower_id=u, followee_id=author_id))
        await sdb.commit()

    scattered = await _scatter_gather_feed(router, u, limit=20, cursor=None)

    single_stmt = (
        select(Post)
        .join(Follow, Follow.followee_id == Post.author_id)
        .where(Follow.follower_id == u)
        .order_by(Post.created_at.desc(), Post.id.desc())
        .limit(20)
    )
    async with pg_schema() as sdb:
        result = await sdb.execute(single_stmt)
        single_db_ids = [post.id for post in result.scalars().all()]

    # The ids themselves differ (independent sequences per schema), but
    # body is unique per post and carries the same ordering information --
    # compare bodies, which pins "same posts, same order" without
    # depending on id equality across schemas.
    async with pg_schema() as sdb:
        result = await sdb.execute(select(Post).where(Post.id.in_(single_db_ids)))
        single_db_posts_by_id = {post.id: post.body for post in result.scalars().all()}
    single_db_bodies = [single_db_posts_by_id[pid] for pid in single_db_ids]

    assert [p.body for p in scattered] == single_db_bodies
