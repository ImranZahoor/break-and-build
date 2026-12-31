"""gateway: the single public entrypoint in front of feed-svc and
posts-core (see services/gateway/app.py).

posts-core and feed-svc are stood in for by tiny stub FastAPI apps, wired
onto the gateway's httpx client via `mounts` (one ASGITransport per
upstream base URL, since the gateway's client talks to two different
hosts). Session validation is stood in for by a fake SessionStore: a
fixed token maps to a fixed user id, everything else resolves to None --
exactly the same shape (`async def get(token) -> int | None`) as the real
`echo.sessions.SessionStore`.

Each test asserts not just the response the client sees, but which
stub(s), if any, were actually reached -- that's what proves routing,
the 401-without-proxying short circuit, and the anti-spoofing header
override all do what they claim.
"""

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response

from services.gateway.app import create_gateway_app

POSTS_CORE_URL = "http://posts-core:8000"
FEED_SVC_URL = "http://feed-svc:8000"

VALID_TOKEN = "valid-token-for-user-a"
USER_A_ID = 7


class FakeSessionStore:
    """Stand-in for echo.sessions.SessionStore: one known token resolves
    to a fixed user id, anything else (missing, forged, unknown) is None."""

    async def get(self, token: str) -> int | None:
        if token == VALID_TOKEN:
            return USER_A_ID
        return None


def make_recording_stub() -> tuple[FastAPI, list[dict]]:
    """A tiny ASGI app that records every request it receives (path and
    the X-User-Id header it saw) and returns a fixed 200 body."""
    calls: list[dict] = []
    stub = FastAPI()

    @stub.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def catch_all(path: str, request: Request) -> dict:
        calls.append({"path": "/" + path, "x_user_id": request.headers.get("x-user-id")})
        return {"ok": True}

    return stub, calls


def build_app() -> tuple[FastAPI, list[dict], list[dict]]:
    posts_core_stub, posts_core_calls = make_recording_stub()
    feed_svc_stub, feed_svc_calls = make_recording_stub()

    app = create_gateway_app()
    app.state.store = FakeSessionStore()
    app.state.http = httpx.AsyncClient(
        mounts={
            f"all://{httpx.URL(POSTS_CORE_URL).host}": httpx.ASGITransport(app=posts_core_stub),
            f"all://{httpx.URL(FEED_SVC_URL).host}": httpx.ASGITransport(app=feed_svc_stub),
        }
    )
    return app, posts_core_calls, feed_svc_calls


async def make_client(app: FastAPI, cookies: dict | None = None) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(
        transport=transport, base_url="http://gateway", cookies=cookies
    )


async def test_feed_routed_to_feed_svc_with_user_header():
    app, posts_core_calls, feed_svc_calls = build_app()

    async with await make_client(app, cookies={"echo_session": VALID_TOKEN}) as client:
        r = await client.get("/feed")

    assert r.status_code == 200
    assert posts_core_calls == []
    assert feed_svc_calls == [{"path": "/feed", "x_user_id": str(USER_A_ID)}]


async def test_other_path_routed_to_posts_core():
    app, posts_core_calls, feed_svc_calls = build_app()

    async with await make_client(app, cookies={"echo_session": VALID_TOKEN}) as client:
        r = await client.get("/posts/1")

    assert r.status_code == 200
    assert feed_svc_calls == []
    assert posts_core_calls == [{"path": "/posts/1", "x_user_id": str(USER_A_ID)}]


async def test_protected_route_without_session_is_401():
    app, posts_core_calls, feed_svc_calls = build_app()

    async with await make_client(app) as client:
        r = await client.get("/feed")

    assert r.status_code == 401
    assert posts_core_calls == []
    assert feed_svc_calls == []


async def test_protected_route_with_unknown_session_is_401():
    app, posts_core_calls, feed_svc_calls = build_app()

    async with await make_client(app, cookies={"echo_session": "not-a-real-token"}) as client:
        r = await client.get("/feed")

    assert r.status_code == 401
    assert posts_core_calls == []
    assert feed_svc_calls == []


async def test_login_proxies_without_session():
    app, posts_core_calls, feed_svc_calls = build_app()

    async with await make_client(app) as client:
        r = await client.post("/auth/login", json={"username": "a", "password": "b"})

    assert r.status_code == 200
    assert feed_svc_calls == []
    assert posts_core_calls == [{"path": "/auth/login", "x_user_id": None}]


async def test_client_cannot_spoof_user_id():
    app, posts_core_calls, feed_svc_calls = build_app()

    async with await make_client(app, cookies={"echo_session": VALID_TOKEN}) as client:
        r = await client.get("/feed", headers={"X-User-Id": "999"})

    assert r.status_code == 200
    assert feed_svc_calls == [{"path": "/feed", "x_user_id": str(USER_A_ID)}]


async def test_client_cannot_inject_user_id_on_auth_optional_path():
    """Even on a path that never looks at the session (login), a
    client-supplied X-User-Id must still be stripped -- auth-optional
    means "no session required", not "headers pass through untouched"."""
    app, posts_core_calls, feed_svc_calls = build_app()

    async with await make_client(app) as client:
        r = await client.post("/auth/login", headers={"X-User-Id": "999"})

    assert r.status_code == 200
    assert posts_core_calls == [{"path": "/auth/login", "x_user_id": None}]


async def test_multiple_set_cookie_headers_survive_proxy():
    """An upstream response that sets TWO Set-Cookie headers must reach
    the client as TWO separate, byte-preserved Set-Cookie headers -- not
    one comma-joined header. A dict (or httpx.Headers.items()) collapses
    repeats, so this proves the gateway forwards from the raw header list
    instead."""
    stub = FastAPI()

    @stub.api_route("/{path:path}", methods=["GET", "POST"])
    async def set_two_cookies(path: str) -> Response:
        response = Response(content=b"ok")
        response.raw_headers.append((b"set-cookie", b"a=1; Path=/"))
        response.raw_headers.append((b"set-cookie", b"b=2; Path=/"))
        return response

    app = create_gateway_app()
    app.state.store = FakeSessionStore()
    app.state.http = httpx.AsyncClient(
        mounts={
            f"all://{httpx.URL(POSTS_CORE_URL).host}": httpx.ASGITransport(app=stub),
        }
    )

    async with await make_client(app, cookies={"echo_session": VALID_TOKEN}) as client:
        r = await client.get("/posts/1")

    assert r.status_code == 200
    set_cookies = r.headers.get_list("set-cookie")
    assert len(set_cookies) == 2
    assert "a=1; Path=/" in set_cookies
    assert "b=2; Path=/" in set_cookies
