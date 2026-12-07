"""App factory. Routers for auth/posts/etc. register here in later tasks."""

from fastapi import FastAPI


def create_app() -> FastAPI:
    app = FastAPI(title="echo")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
