"""Tests for the W3C traceparent helper + ASGI middleware in services/tracing.py.

Pure logic, no DB/network. The middleware tests build a tiny FastAPI app
in-memory and drive it with TestClient.
"""

import re

from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.tracing import (
    TRACEPARENT_HEADER,
    TraceMiddleware,
    current_trace_id,
    generate_traceparent,
    parse_trace_id,
    propagation_header,
)

TRACEPARENT_RE = re.compile(r"^00-[0-9a-f]{32}-[0-9a-f]{16}-01$")
TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def test_generate_is_valid_and_unique():
    first = generate_traceparent()
    second = generate_traceparent()

    assert TRACEPARENT_RE.match(first)
    assert TRACEPARENT_RE.match(second)
    assert first != second


def test_parse_valid_and_invalid():
    known_trace_id = "a" * 32
    valid = f"00-{known_trace_id}-{'b' * 16}-01"
    assert parse_trace_id(valid) == known_trace_id

    assert parse_trace_id(None) is None
    assert parse_trace_id("") is None
    assert parse_trace_id("garbage") is None
    assert parse_trace_id("00-abc-def") is None
    assert parse_trace_id(f"00-{'0' * 32}-{'b' * 16}-01") is None
    assert parse_trace_id(f"00-{known_trace_id}-{'0' * 16}-01") is None
    assert parse_trace_id(f"01-{known_trace_id}-{'b' * 16}-01") is None


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(TraceMiddleware, service="t")

    @app.get("/probe")
    def probe():
        return {"tid": current_trace_id()}

    return app


def test_middleware_reuses_incoming_trace_id():
    app = _build_app()
    client = TestClient(app)

    known_trace_id = "c" * 32
    known_traceparent = f"00-{known_trace_id}-{'d' * 16}-01"

    response = client.get("/probe", headers={TRACEPARENT_HEADER: known_traceparent})

    assert response.status_code == 200
    assert response.json()["tid"] == known_trace_id


def test_middleware_generates_when_absent():
    app = _build_app()
    client = TestClient(app)

    response = client.get("/probe")

    assert response.status_code == 200
    tid = response.json()["tid"]
    assert tid is not None
    assert TRACE_ID_RE.match(tid)


def test_propagation_header_keeps_trace_id():
    trace_id = "a" * 32

    first = propagation_header(trace_id)
    second = propagation_header(trace_id)

    assert set(first) == {TRACEPARENT_HEADER}
    parts = first[TRACEPARENT_HEADER].split("-")
    assert len(parts) == 4
    assert parts[0] == "00"
    assert parts[1] == trace_id
    assert re.match(r"^[0-9a-f]{16}$", parts[2])
    assert parts[3] == "01"

    assert first[TRACEPARENT_HEADER] != second[TRACEPARENT_HEADER]
