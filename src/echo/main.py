"""App factory. Routers for auth/posts/etc. register here in later tasks."""

from fastapi import FastAPI
from prometheus_fastapi_instrumentator import Instrumentator

from echo.routers import auth, drops, posts, social
from echo.sessions import SessionStore


def create_app() -> FastAPI:
    app = FastAPI(title="echo")

    # In-process session store, one per app instance (see sessions.py).
    app.state.session_store = SessionStore()

    app.include_router(auth.router)
    app.include_router(posts.router)
    app.include_router(social.router)
    app.include_router(drops.router)

    # Exposes GET /metrics with the default request-duration histogram
    # (http_request_duration_seconds) plus request counts, in flight, etc.
    Instrumentator().instrument(app).expose(app)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
