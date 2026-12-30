"""Stage-04e task 2: wiring create_post/get_post through the ShardRouter.

`test_post_lands_on_author_shard` exercises `_write_post` (the helper
`create_post` delegates to) directly against a session the `shards` fixture's
router picked for a given author id, then checks the post row's physical
schema -- present on the one shard the author's id hashes to, absent from
the other two. That is the actual unit under test here: the router already
has its own pure-logic tests (test_sharding.py), and this is a committed,
cross-connection fixture (like `pg_schema`), so the FK-constrained
User/Post rows this test writes are genuinely visible across sessions.

`test_unsharded_create_post_unchanged` is a guard: the default (unsharded)
app wiring must behave exactly as it did before this stage, through the
normal `client`/`as_user` fixtures.
"""

from echo.config import get_settings
from echo.models import Post, User
from echo.routers.posts import _write_post


async def test_post_lands_on_author_shard(shards):
    router, schemas = shards
    settings = get_settings()

    # Find a user id that hashes to shard 0, so the test is deterministic
    # about which shard it expects the post to land on.
    author_id = next(k for k in range(10_000) if router.shard_index_for(k) == 0)
    target_index = router.shard_index_for(author_id)
    assert target_index == 0

    async with router.sessionmaker_for(author_id)() as sdb:
        # Posts.author_id is a FK to users.id, enforced per-schema (each
        # shard is a fully separate schema here) -- seed the matching user
        # row on the same shard before writing the post.
        sdb.add(User(id=author_id, username=f"shard_user_{author_id}", password_hash="x"))
        await sdb.flush()
        post = await _write_post(
            sdb,
            author_id=author_id,
            body="sharded post",
            image_path=None,
            settings=settings,
        )
        post_id = post.id

    for index, sessionmaker in enumerate(router.all_sessionmakers()):
        async with sessionmaker() as sdb:
            found = await sdb.get(Post, post_id)
        if index == target_index:
            assert found is not None
            assert found.author_id == author_id
        else:
            assert found is None


async def test_unsharded_create_post_unchanged(client, as_user):
    r = await as_user.post("/posts", data={"body": "unsharded guard"})
    assert r.status_code == 201
    post_id = r.json()["id"]

    r = await as_user.get(f"/posts/{post_id}")
    assert r.status_code == 200
    assert r.json()["body"] == "unsharded guard"
