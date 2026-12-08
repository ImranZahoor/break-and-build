"""Auth tests: signup/login/logout and the in-process session contract.

Status codes are a contract later tasks rely on: duplicate username -> 409,
bad credentials -> 401, missing/invalid session on a protected route -> 401.
"""


async def test_signup_then_login_sets_cookie(client):
    r = await client.post("/auth/signup", json={"username": "alice", "password": "secret123"})
    assert r.status_code == 201
    body = r.json()
    assert body["username"] == "alice"
    assert "id" in body
    assert "password" not in body
    assert "password_hash" not in body

    r = await client.post("/auth/login", json={"username": "alice", "password": "secret123"})
    assert r.status_code == 200
    assert "echo_session" in r.cookies

    r = await client.get("/me")
    assert r.status_code == 200
    assert r.json()["username"] == "alice"


async def test_duplicate_signup_returns_409(client):
    r = await client.post("/auth/signup", json={"username": "bob", "password": "secret123"})
    assert r.status_code == 201

    r = await client.post("/auth/signup", json={"username": "bob", "password": "other456"})
    assert r.status_code == 409


async def test_login_bad_password_returns_401(client):
    await client.post("/auth/signup", json={"username": "carol", "password": "secret123"})

    r = await client.post("/auth/login", json={"username": "carol", "password": "wrong"})
    assert r.status_code == 401


async def test_login_unknown_user_returns_401(client):
    r = await client.post("/auth/login", json={"username": "ghost", "password": "whatever"})
    assert r.status_code == 401


async def test_signup_overlong_username_returns_422(client):
    r = await client.post(
        "/auth/signup", json={"username": "a" * 51, "password": "secret123"}
    )
    assert r.status_code == 422


async def test_me_without_session_returns_401(client):
    r = await client.get("/me")
    assert r.status_code == 401


async def test_logout_clears_session(client):
    await client.post("/auth/signup", json={"username": "dave", "password": "secret123"})
    await client.post("/auth/login", json={"username": "dave", "password": "secret123"})

    r = await client.get("/me")
    assert r.status_code == 200

    r = await client.post("/auth/logout")
    assert r.status_code == 204

    r = await client.get("/me")
    assert r.status_code == 401
