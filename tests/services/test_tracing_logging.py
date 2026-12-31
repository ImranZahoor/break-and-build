"""Stage 05c: the trace id is not just propagated, it is actually LOGGED.

TraceMiddleware logs one INFO line per request with the trace id and
service name, but under a bare `uvicorn ... --factory` process the
`services.tracing` logger sits at effective level WARNING with no handler
on root, so those lines never reach stdout -- `docker compose logs | grep
trace_id=` finds nothing. `configure_logging()` fixes that by attaching a
single stdout handler to the root logger at INFO.

These tests prove the fix without a running container: the trace line is
emitted at INFO (captured via caplog) with the request's trace id and
service name in it, and `configure_logging()` is idempotent (a second
call does not stack a duplicate stdout handler).
"""

import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.tracing import (
    TRACEPARENT_HEADER,
    TraceMiddleware,
    configure_logging,
    current_trace_id,
)

_TRACE_LOG_HANDLER_FLAG = "_echo_trace_log_handler"


def _build_app(service: str) -> FastAPI:
    app = FastAPI()
    app.add_middleware(TraceMiddleware, service=service)

    @app.get("/probe")
    def probe():
        return {"tid": current_trace_id()}

    return app


def _trace_handler_count() -> int:
    root = logging.getLogger()
    return sum(
        1 for handler in root.handlers if getattr(handler, _TRACE_LOG_HANDLER_FLAG, False)
    )


def test_trace_line_is_emitted_at_info(caplog):
    configure_logging()
    app = _build_app("gateway")
    client = TestClient(app)

    known_trace_id = "a" * 32
    known_traceparent = f"00-{known_trace_id}-{'b' * 16}-01"

    with caplog.at_level(logging.INFO, logger="services.tracing"):
        response = client.get("/probe", headers={TRACEPARENT_HEADER: known_traceparent})

    assert response.status_code == 200

    matching = [
        record
        for record in caplog.records
        if f"trace_id={known_trace_id}" in record.getMessage()
        and "service=gateway" in record.getMessage()
    ]
    assert len(matching) == 1
    assert matching[0].levelno == logging.INFO


def test_configure_logging_is_idempotent():
    configure_logging()
    first_count = _trace_handler_count()
    assert first_count == 1

    configure_logging()
    assert _trace_handler_count() == 1
