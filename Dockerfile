FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

ENV UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_COMPILE_BYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

COPY pyproject.toml uv.lock ./
RUN uv sync --no-dev --no-install-project

COPY src ./src
RUN uv sync --no-dev

# services/ (stage-05a's split: posts-core-relay, feed-svc, feed-worker,
# gateway -- see docker-compose.microservices.yml) is a plain top-level
# package, not part of the echo project uv just installed -- copying it
# in is enough, since WORKDIR /app is already on sys.path for `python -m
# services.<...>` and for uvicorn's module:factory imports.
COPY services ./services

EXPOSE 8000

CMD ["uvicorn", "echo.main:app", "--host", "0.0.0.0", "--port", "8000"]
