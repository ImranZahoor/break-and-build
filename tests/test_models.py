"""Model tests: shape of each table plus the integrity constraints later
tasks depend on (unique username, composite PKs on Follow/Like/DropClaim)."""

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from echo.models import Drop, DropClaim, Follow, Like, Post, User


async def test_create_user(db_session):
    user = User(username="alice", password_hash="hash")
    db_session.add(user)
    await db_session.flush()

    assert user.id is not None
    assert user.created_at is not None


async def test_username_is_unique(db_session):
    db_session.add(User(username="alice", password_hash="hash1"))
    await db_session.flush()

    db_session.add(User(username="alice", password_hash="hash2"))
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_create_post(db_session):
    author = User(username="alice", password_hash="hash")
    db_session.add(author)
    await db_session.flush()

    post = Post(author_id=author.id, body="hello world", image_path=None)
    db_session.add(post)
    await db_session.flush()

    assert post.id is not None
    assert post.created_at is not None
    assert post.image_path is None


async def test_follow_composite_pk(db_session):
    alice = User(username="alice", password_hash="hash")
    bob = User(username="bob", password_hash="hash")
    db_session.add_all([alice, bob])
    await db_session.flush()

    db_session.add(Follow(follower_id=alice.id, followee_id=bob.id))
    await db_session.flush()

    db_session.add(Follow(follower_id=alice.id, followee_id=bob.id))
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_like_is_unique_per_user_post(db_session):
    alice = User(username="alice", password_hash="hash")
    db_session.add(alice)
    await db_session.flush()

    post = Post(author_id=alice.id, body="hello world")
    db_session.add(post)
    await db_session.flush()

    db_session.add(Like(user_id=alice.id, post_id=post.id))
    await db_session.flush()

    # inserting the same (user_id, post_id) twice raises IntegrityError
    db_session.add(Like(user_id=alice.id, post_id=post.id))
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_create_drop_defaults_claimed_count_to_zero(db_session):
    drop = Drop(title="limited drop", capacity=10)
    db_session.add(drop)
    await db_session.flush()

    assert drop.id is not None
    assert drop.claimed_count == 0
    assert drop.created_at is not None


async def test_drop_claim_composite_pk(db_session):
    alice = User(username="alice", password_hash="hash")
    db_session.add(alice)
    await db_session.flush()

    drop = Drop(title="limited drop", capacity=10)
    db_session.add(drop)
    await db_session.flush()

    db_session.add(DropClaim(drop_id=drop.id, user_id=alice.id))
    await db_session.flush()

    db_session.add(DropClaim(drop_id=drop.id, user_id=alice.id))
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_query_roundtrip(db_session):
    alice = User(username="alice", password_hash="hash")
    db_session.add(alice)
    await db_session.flush()

    rows = (await db_session.execute(select(User))).scalars().all()
    assert [r.username for r in rows] == ["alice"]
