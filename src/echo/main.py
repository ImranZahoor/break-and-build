"""App factory. Routers for auth/posts/etc. register here in later tasks."""

from fastapi import FastAPI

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

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
