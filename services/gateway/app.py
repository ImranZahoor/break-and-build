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
from services import discovery
from services.tracing import (
    TraceMiddleware,
    configure_logging,
    current_trace_id,
    propagation_header,
)

from .config import build_session_store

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
        return discovery.resolve("feed-svc")
    return discovery.resolve("posts-core")


def create_gateway_app() -> FastAPI:
    configure_logging()
    app = FastAPI(title="gateway")
    app.state.http = httpx.AsyncClient()
    app.state.store = build_session_store()
    app.add_middleware(TraceMiddleware, service="gateway")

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

        # Additive: forward the current request's trace id downstream so
        # one external request carries one trace id across every hop.
        # TraceMiddleware above has already set this by the time this
        # handler runs, so it's never None here -- but current_trace_id()
        # could in principle be None outside a traced request, and
        # propagation_header(None) would be wrong, hence the guard.
        trace_id = current_trace_id()
        if trace_id is not None:
            headers.update(propagation_header(trace_id))

        body = await request.body()

        upstream = await http.request(
            request.method,
            target + full_path,
            params=request.query_params,
            headers=headers,
            content=body,
        )

        # Build raw (name, value) byte pairs rather than a dict: a dict --
        # and httpx.Headers.items(), which comma-joins repeats -- would
        # collapse duplicate response headers into one. Some upstream
        # responses legitimately send a header more than once (most
        # notably multiple Set-Cookie headers), and comma-joining those
        # corrupts them (a cookie's Expires attribute even contains a
        # comma itself). Iterating .raw preserves each occurrence
        # byte-for-byte, so N upstream Set-Cookie headers stay N headers.
        body = upstream.content
        raw_headers = [
            (name, value)
            for name, value in upstream.headers.raw
            if name.decode("latin-1").lower() not in HOP_BY_HOP_RESPONSE_HEADERS
        ]
        # content-length was stripped above (hop-by-hop); set it from the
        # body we actually forward so the downstream framing is correct.
        raw_headers.append((b"content-length", str(len(body)).encode("latin-1")))

        response = Response(content=body, status_code=upstream.status_code)
        response.raw_headers = raw_headers
        return response

    return app
