"""Drops tests: naive check-then-act claim, single-threaded correctness only.

The claim race between different users under concurrency is intentional and
unguarded (see routers/drops.py) -- it is the teaching payload of a later
module. These tests only assert correctness for sequential claims on one
process: capacity fills up, a late claimant gets sold out, and a repeat by
the same user is rejected instead of consuming another slot.
"""

import uuid

from echo.models import Drop


async def _login_as_new_user(client) -> None:
    """Sign up and log in as a fresh user, replacing whatever session cookie
    the client currently holds. Claims run sequentially in these tests, so
    reusing one httpx client across several "users" is enough -- no
    concurrency, just a different session for each claim."""
    username = f"user_{uuid.uuid4().hex[:12]}"
    password = "secret123"
    r = await client.post("/auth/signup", json={"username": username, "password": password})
    assert r.status_code == 201
    r = await client.post("/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200


async def test_create_drop_returns_201_with_zero_claimed_count(client, as_user):
    r = await as_user.post("/drops", json={"title": "limited sneakers", "capacity": 3})
    assert r.status_code == 201
    body = r.json()
    assert body["title"] == "limited sneakers"
    assert body["capacity"] == 3
    assert body["claimed_count"] == 0


async def test_create_drop_zero_capacity_returns_422(client, as_user):
    r = await as_user.post("/drops", json={"title": "sold out forever", "capacity": 0})
    assert r.status_code == 422


async def test_create_drop_requires_auth(client):
    r = await client.post("/drops", json={"title": "no auth", "capacity": 1})
    assert r.status_code == 401


async def test_get_drop_returns_200(client, as_user):
    r = await as_user.post("/drops", json={"title": "fetch me", "capacity": 1})
    drop_id = r.json()["id"]

    r = await as_user.get(f"/drops/{drop_id}")
    assert r.status_code == 200
    assert r.json()["title"] == "fetch me"


async def test_get_drop_missing_returns_404(client, as_user):
    r = await as_user.get("/drops/999999")
    assert r.status_code == 404


async def test_claim_requires_auth(client, db_session):
    # `client` and `as_user` share one cookie jar (as_user just logs the
    # same client in), so an unauthenticated check needs a drop made
    # directly through the db, not through an authenticated request.
    drop = Drop(title="needs auth", capacity=1)
    db_session.add(drop)
    await db_session.flush()

    r = await client.post(f"/drops/{drop.id}/claim")
    assert r.status_code == 401


async def test_claim_missing_drop_returns_404(client, as_user):
    r = await as_user.post("/drops/999999/claim")
    assert r.status_code == 404


async def test_claim_succeeds_until_capacity(client, as_user):
    r = await as_user.post("/drops", json={"title": "two slots", "capacity": 2})
    drop_id = r.json()["id"]

    # as_user is already logged in -- claimant #1.
    r = await as_user.post(f"/drops/{drop_id}/claim")
    assert r.status_code == 201
    assert r.json()["claimed_count"] == 1

    await _login_as_new_user(as_user)
    r = await as_user.post(f"/drops/{drop_id}/claim")
    assert r.status_code == 201
    assert r.json()["claimed_count"] == 2


async def test_claim_sold_out_returns_409(client, as_user):
    r = await as_user.post("/drops", json={"title": "one of one", "capacity": 1})
    drop_id = r.json()["id"]

    r = await as_user.post(f"/drops/{drop_id}/claim")
    assert r.status_code == 201

    await _login_as_new_user(as_user)
    r = await as_user.post(f"/drops/{drop_id}/claim")
    assert r.status_code == 409
    assert r.json()["detail"] == "sold out"


async def test_double_claim_same_user_returns_409(client, as_user):
    r = await as_user.post("/drops", json={"title": "no doubles", "capacity": 5})
    drop_id = r.json()["id"]

    r = await as_user.post(f"/drops/{drop_id}/claim")
    assert r.status_code == 201

    r = await as_user.post(f"/drops/{drop_id}/claim")
    assert r.status_code == 409
    assert r.json()["detail"] == "already claimed"
