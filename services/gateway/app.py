"""gateway: the single public entrypoint for Echo's split services
(services/posts_core, services/feed_svc). It is the only thing allowed to
set `X-User-Id` -- it validates the `echo_session` cookie against the
shared session store (the same Redis-backed store posts-core's login/
signup write to) and, for routes that require auth, forwards a trusted
`X-User-Id` derived from that lookup. Any `X-User-Id` a client sent is
stripped before proxying, so a client can never spoof another user's
identity by just setting the header itself.

Routing is a path check: `/feed` (and anything under it) goes to
feed-svc; everything else -- including posts-core's own routes and the
auth-optional ones below -- goes to posts-core. See config.py for how the
two upstream URLs are resolved (env-configured discovery, the service
registry for this split).

`app.state.http` and `app.state.store` are built from config.py by
default, but a test can overwrite either (an httpx.AsyncClient wired to
ASGITransport stubs via `mounts`, a fake session store) before issuing
requests.
"""

from typing import Annotated

import httpx
from fastapi import Cookie, FastAPI, HTTPException, Request, Response

from echo.sessions import SessionStore

from .config import FEED_SVC_URL, POSTS_CORE_URL, build_session_store

# Proxied without requiring (or looking at) a session: there's no user
# identity yet to resolve at signup/login, and healthz is an
# unauthenticated liveness check.
AUTH_OPTIONAL_PATHS = {"/auth/signup", "/auth/login", "/healthz"}

# Request headers dropped before proxying upstream:
#  - host: the gateway's own Host header, meaningless to the upstream
#  - content-length: httpx recomputes this itself from the forwarded body
#  - x-user-id: the one header a client must never be allowed to set --
#    only the gateway, after validating the session, may add this
HOP_BY_HOP_REQUEST_HEADERS = {"host", "content-length", "x-user-id"}

# Response headers dropped before returning downstream's response: these
# describe the downstream connection/framing, not the gateway's own.
HOP_BY_HOP_RESPONSE_HEADERS = {"content-length", "transfer-encoding", "connection"}


def get_http(request: Request) -> httpx.AsyncClient:
    return request.app.state.http


def get_store(request: Request) -> SessionStore:
    return request.app.state.store


def _target_base_url(path: str) -> str:
    if path == "/feed" or path.startswith("/feed/"):
        return FEED_SVC_URL
    return POSTS_CORE_URL


def create_gateway_app() -> FastAPI:
    app = FastAPI(title="gateway")
    app.state.http = httpx.AsyncClient()
    app.state.store = build_session_store()

    @app.api_route(
        "/{path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    )
    async def proxy(
        path: str,
        request: Request,
        echo_session: Annotated[str | None, Cookie()] = None,
    ) -> Response:
        full_path = "/" + path
        target = _target_base_url(full_path)
        http = get_http(request)

        headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower() not in HOP_BY_HOP_REQUEST_HEADERS
        }

        if full_path not in AUTH_OPTIONAL_PATHS:
            store = get_store(request)
            user_id = None if echo_session is None else await store.get(echo_session)
            if user_id is None:
                raise HTTPException(status_code=401, detail="not authenticated")
            headers["x-user-id"] = str(user_id)

        body = await request.body()

        upstream = await http.request(
            request.method,
            target + full_path,
            params=request.query_params,
            headers=headers,
            content=body,
        )

        response_headers = {
            key: value
            for key, value in upstream.headers.items()
            if key.lower() not in HOP_BY_HOP_RESPONSE_HEADERS
        }

        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            headers=response_headers,
        )

    return app
