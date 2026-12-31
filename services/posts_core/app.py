"""posts-core's own entrypoint: the existing monolith app
(`echo.main.create_app`), unchanged, with `TraceMiddleware` added on top.

This is the ONLY place posts-core gets tracing -- `src/echo` itself is not
touched. The compose profile's `posts-core` service runs this wrapper
(`create_posts_core_app`, via `--factory`) instead of `echo.main:app`
directly so every request posts-core serves gets logged with the trace
id it arrived carrying (or minted, if none did).
"""

from fastapi import FastAPI

from echo.main import create_app

from services.tracing import TraceMiddleware, configure_logging


def create_posts_core_app() -> FastAPI:
    configure_logging()
    app = create_app()
    app.add_middleware(TraceMiddleware, service="posts-core")
    return app
