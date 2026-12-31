"""W3C traceparent helper for the split services (gateway, feed-svc,
posts-core).

This module is pure logic: a traceparent generator/parser, a contextvar
that holds the current request's trace id, an ASGI middleware that reads
an incoming `traceparent` header (or mints a fresh trace id if absent)
and logs it, and a helper to build the header a service forwards on an
outbound call so the trace id survives across hops.

No FastAPI app wiring lives here -- that is a separate task that installs
`TraceMiddleware` into each service's app.
"""

import contextvars
import logging
import os
import sys

from starlette.middleware.base import BaseHTTPMiddleware

TRACEPARENT_HEADER = "traceparent"

logger = logging.getLogger(__name__)

# Marks the StreamHandler configure_logging() attaches, so repeated calls
# (one per app factory, plus any reload) can recognise their own handler
# and not stack a second copy that double-logs every line.
_TRACE_LOG_HANDLER_FLAG = "_echo_trace_log_handler"
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


def configure_logging() -> None:
    """Idempotently route trace logs to stdout at INFO.

    TraceMiddleware logs via `logging.getLogger("services.tracing")`, which
    under a bare `uvicorn ... --factory` process sits at effective level
    WARNING with no handler on the root logger, so its INFO lines are
    dropped before they reach stdout and `docker compose logs | grep
    trace_id=` finds nothing. This attaches one StreamHandler(stdout) to
    the root logger at INFO so those lines actually appear.

    Uvicorn configures only its own `uvicorn`/`uvicorn.access`/
    `uvicorn.error` loggers, not root, so a root handler coexists with it
    and does not double-log uvicorn's access lines. Each service's app
    factory calls this, and a factory can run more than once (reload,
    tests), so the handler is tagged and only added when an equivalent one
    is not already present.
    """
    root = logging.getLogger()
    already_present = any(
        getattr(handler, _TRACE_LOG_HANDLER_FLAG, False) for handler in root.handlers
    )
    if not already_present:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        setattr(handler, _TRACE_LOG_HANDLER_FLAG, True)
        root.addHandler(handler)
    if root.level > logging.INFO or root.level == logging.NOTSET:
        root.setLevel(logging.INFO)

_trace_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "trace_id", default=None
)


def _random_trace_id() -> int:
    trace_id = int.from_bytes(os.urandom(16), "big")
    return trace_id | 1


def _random_span_id() -> int:
    span_id = int.from_bytes(os.urandom(8), "big")
    return span_id | 1


def generate_traceparent() -> str:
    """Mint a fresh W3C traceparent with a random trace id and span id."""
    trace_id = _random_trace_id()
    span_id = _random_span_id()
    return f"00-{trace_id:032x}-{span_id:016x}-01"


def parse_trace_id(traceparent: str | None) -> str | None:
    """Return the 32-hex trace-id field of `traceparent` iff it is a
    structurally valid W3C traceparent, else None.
    """
    if not traceparent:
        return None

    parts = traceparent.split("-")
    if len(parts) != 4:
        return None

    version, trace_id, span_id, _flags = parts
    if version != "00":
        return None
    if len(trace_id) != 32 or not _is_lowercase_hex(trace_id):
        return None
    if trace_id == "0" * 32:
        return None
    if len(span_id) != 16 or not _is_lowercase_hex(span_id):
        return None
    if span_id == "0" * 16:
        return None

    return trace_id


def _is_lowercase_hex(value: str) -> bool:
    return all(c in "0123456789abcdef" for c in value)


def current_trace_id() -> str | None:
    """Return the current request's trace id, or None outside a request."""
    return _trace_id_var.get()


class TraceMiddleware(BaseHTTPMiddleware):
    """Reuse an incoming traceparent's trace id, or mint a fresh one, and
    make it available via `current_trace_id()` for the duration of the
    request.
    """

    def __init__(self, app, service: str):
        super().__init__(app)
        self.service = service

    async def dispatch(self, request, call_next):
        incoming = request.headers.get(TRACEPARENT_HEADER)
        tid = parse_trace_id(incoming) or parse_trace_id(generate_traceparent())

        token = _trace_id_var.set(tid)
        try:
            logger.info(
                "%s %s trace_id=%s service=%s",
                request.method,
                request.url.path,
                tid,
                self.service,
            )
            return await call_next(request)
        finally:
            _trace_id_var.reset(token)


def propagation_header(trace_id: str) -> dict[str, str]:
    """Build the traceparent header a service forwards on an outbound
    call: same trace id, fresh span id.
    """
    span_id = _random_span_id()
    return {TRACEPARENT_HEADER: f"00-{trace_id}-{span_id:016x}-01"}
