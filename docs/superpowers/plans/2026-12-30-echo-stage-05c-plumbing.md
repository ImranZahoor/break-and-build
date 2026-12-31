# Echo Stage 05c (Gateway, discovery, tracing) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make a request followable across the split: give the gateway, feed-svc, and posts-core a shared distributed trace id (W3C traceparent) generated at the edge and propagated and logged through every hop, and make service discovery explicit as a small env-backed registry the gateway resolves through.

**Architecture:** A new `services/tracing.py` holds a W3C `traceparent` generate/parse helper, an ASGI middleware that ensures every request has a trace id (reusing an incoming one or minting a fresh one), stashes it in a contextvar, and logs the request with it, plus a helper to emit the propagation header on outbound calls. The gateway and feed-svc install the middleware and forward the trace header on their outbound calls; posts-core gets the middleware via a thin `services/posts_core/app.py` wrapper around the monolith app (so `src/echo` stays untouched), and the compose profile points posts-core at that wrapper. A small `services/discovery.py` registry resolves a service name to its URL from env, which the gateway uses for routing.

**Tech Stack:** Python 3.12 (uv), FastAPI/Starlette ASGI middleware, httpx, contextvars, logging. No new dependencies; OpenTelemetry is named in the docs, not added.

**Spec:** `docs/superpowers/specs/2026-12-30-echo-module-05-microservices-design.md` (Module 5, topic 5.4)

## Global Constraints

- Build on stage-05b (branch `build/module-05`, stacked). Plumbing (gateway/discovery/tracing) ONLY.
- The monolith stays byte-for-byte intact: `src/echo` is NOT modified. posts-core gets tracing via a NEW `services/posts_core/app.py` wrapper that imports and wraps `echo.main`'s app; the monolith app and all 156 existing tests pass unchanged.
- feed-svc stays graph-free (no `echo.models`/`echo.db`/`Follow`/Postgres). Tracing is pure in-process (contextvars + logging).
- Discovery is an env-configured registry (the existing `POSTS_CORE_URL`/`FEED_SVC_URL` reframed through a `resolve(name)` lookup); real DNS/Consul/k8s is NAMED in the docs, not built. Distributed tracing is the genuinely-new content of this stage; OpenTelemetry is NAMED, not added.
- The trace id is W3C traceparent format (`00-<32 hex trace-id>-<16 hex span-id>-<2 hex flags>`); an incoming valid `traceparent` is reused (so the id is stable across hops), an absent/invalid one is regenerated at the gateway edge.
- Behavior preserved: adding tracing/discovery changes no response body or status; the healthy and degraded feed paths, the auth/anti-spoof boundary, and the saga are all unchanged. The only observable additions are a propagated header and log lines.
- COMMIT STYLE + DOC PROSE: short lowercase subjects; NO Co-Authored-By; NO Claude attribution; no em-dashes/en-dashes/scare quotes/fluff.
- Ends on tag `stage-05c-plumbing` (controller creates after final review).

## Review Focus

- **The trace id is stable across hops:** a single external request reaching gateway -> feed-svc -> posts-core carries ONE trace id in all three services' logs, not three different ones. Pinned in Task 2.
- **The gateway mints a trace id when the client sends none, and reuses a valid incoming one:** pinned in Task 1 (parse/generate) and Task 2 (wiring).
- **No identity/behavior regression:** tracing must not disturb the `X-User-Id` strip/forward, the routing, the degraded fallback, or any status/body. Pinned in Task 2.
- **posts-core tracing via the wrapper does not change the monolith:** `src/echo` untouched, the wrapper only adds middleware; the monolith's own `uvicorn echo.main:app` run is unaffected. Pinned in Task 2 and Task 3.
- **Discovery resolve is total and env-driven:** an unknown service name is a clear error, a known one resolves to its env URL. Pinned in Task 2 (discovery).

---

## Task 1: the tracing library

**Files:**
- Create: `services/tracing.py`
- Test: `tests/services/test_tracing.py`

**Interfaces:**
- Produces in `services/tracing.py`:
  - `TRACEPARENT_HEADER = "traceparent"`.
  - `def generate_traceparent() -> str` -- a fresh W3C traceparent: `f"00-{trace_id:032x}-{span_id:016x}-01"` where `trace_id` is 128-bit and `span_id` is 64-bit. Use `os.urandom`-derived ints (NOT `random`/`Math.random`-style; `int.from_bytes(os.urandom(16))`), since the harness forbids `Math.random`/`random` only matters for JS -- Python `secrets`/`os.urandom` is fine and correct here.
  - `def parse_trace_id(traceparent: str | None) -> str | None` -- return the 32-hex trace-id field if `traceparent` is a structurally valid W3C traceparent (4 dash-separated fields, version `00`, 32-hex trace id not all zeros, 16-hex span id not all zeros), else `None`.
  - `def current_trace_id() -> str | None` -- read the contextvar set by the middleware (None outside a request).
  - `class TraceMiddleware` (a Starlette `BaseHTTPMiddleware` subclass, or a pure ASGI middleware): on each request, take the incoming `traceparent` header; if `parse_trace_id` returns a value, reuse that trace id, else `generate_traceparent()`; set the trace id into the contextvar for the duration of the request; log one line `method path trace_id=<id> service=<name>` at INFO (the service name passed to the middleware constructor). Reset the contextvar in a finally.
  - `def propagation_header(trace_id: str) -> dict[str, str]` -- `{TRACEPARENT_HEADER: f"00-{trace_id}-{new_span:016x}-01"}` for forwarding on an outbound call (a fresh span id, same trace id). A caller without a current trace id passes the one it has.

- [ ] **Step 1: Write failing tests** (`tests/services/test_tracing.py`, no DB/network):
  - `test_generate_is_valid_and_unique`: `generate_traceparent()` matches the W3C shape (regex `^00-[0-9a-f]{32}-[0-9a-f]{16}-01$`) and two calls differ.
  - `test_parse_valid_and_invalid`: `parse_trace_id` returns the 32-hex id for a valid traceparent; returns None for `None`, `""`, a malformed string, an all-zero trace id, and a wrong version.
  - `test_middleware_reuses_incoming_trace_id`: wrap a tiny app with `TraceMiddleware(service="t")`, issue a request with a valid incoming `traceparent`, and assert the app saw `current_trace_id()` equal to that incoming trace id (expose it via a test route that returns `current_trace_id()`).
  - `test_middleware_generates_when_absent`: a request with no traceparent -> the route sees a non-None 32-hex `current_trace_id()`.
  - `test_propagation_header_keeps_trace_id`: `propagation_header(tid)` returns a traceparent whose trace-id field equals `tid` but with a fresh span id.
- [ ] **Step 2: Run, confirm fail.**
- [ ] **Step 3: Implement `services/tracing.py`.** contextvar for the current trace id; the middleware sets/resets it and logs.
- [ ] **Step 4: Run, confirm pass**, then full suite `uv run pytest -q` (156 + new).
- [ ] **Step 5: Commit** -- `git commit -m "add distributed tracing helper and middleware"`

---

## Task 2: wire tracing + discovery across the three services

**Files:**
- Create: `services/discovery.py`, `services/posts_core/app.py`
- Modify: `services/gateway/app.py` (install middleware, resolve via discovery, forward traceparent), `services/feed_svc/app.py` (install middleware, forward traceparent on the hydrate call), `docker-compose.microservices.yml` (point posts-core at the wrapper app)
- Test: `tests/services/test_tracing_propagation.py`

**Interfaces:**
- Consumes: `TraceMiddleware`, `current_trace_id`, `propagation_header` from Task 1; the existing gateway/feed-svc apps.
- Produces:
  - `services/discovery.py`: `def resolve(service: str) -> str` -- returns the URL for `"posts-core"` / `"feed-svc"` from env (reusing the existing `POSTS_CORE_URL`/`FEED_SVC_URL` env vars), raising `KeyError`/`ValueError` with a clear message for an unknown name. A module docstring noting this is a minimal env registry and what a real one (DNS/Consul/k8s) adds.
  - `services/posts_core/app.py`: `def create_posts_core_app() -> FastAPI` -- import the monolith app (`from echo.main import create_app`) and add `TraceMiddleware(service="posts-core")` to it, returning the same app. No other change to posts-core behavior.
  - gateway: installs `TraceMiddleware(service="gateway")`; `_target_base_url` (or its replacement) resolves through `discovery.resolve`; on the outbound proxied call it forwards `propagation_header(current_trace_id())` merged into the headers.
  - feed-svc: installs `TraceMiddleware(service="feed-svc")`; the hydrate `http.post` forwards `propagation_header(current_trace_id())`.

- [ ] **Step 1: Write failing tests** (`tests/services/test_tracing_propagation.py`): wire gateway + feed-svc + a posts-core stub (or the real posts-core app via the wrapper) together in-process via httpx ASGITransport, sharing a fakeredis session + a seeded timeline, as the 05a integration test does. Capture the `traceparent` each stub/service received.
  - `test_trace_id_flows_gateway_to_feed_to_posts_core`: an external `GET /feed` with NO incoming traceparent, valid session -> assert the gateway minted a trace id, feed-svc received a traceparent carrying the SAME trace id, and the posts-core hydrate stub received a traceparent carrying that SAME trace id (one id across all three; span ids may differ).
  - `test_incoming_trace_id_is_reused`: the same request WITH a valid incoming `traceparent` -> the trace id seen at posts-core equals the incoming one (not regenerated).
  - `test_discovery_resolves_and_rejects`: `resolve("posts-core")` and `resolve("feed-svc")` return their env URLs; `resolve("nope")` raises.
  - A guard test that the degraded/healthy feed behavior and the `X-User-Id` forwarding are unchanged with tracing installed (reuse a 05a/05b-style assertion: healthy feed still returns hydrated posts; the feed-svc stub still saw the `X-User-Id`).
- [ ] **Step 2: Run, confirm fail.**
- [ ] **Step 3: Implement.** Add the middleware to each app; swap the gateway's URL constants for `discovery.resolve`; forward `propagation_header(current_trace_id())` on the gateway's proxy call and feed-svc's hydrate call (merge into the existing headers dict, do not disturb the `X-User-Id`/hop-by-hop handling). Add `services/posts_core/app.py`. In `docker-compose.microservices.yml`, give the `posts-core` service a `command` running the wrapper: `["uvicorn", "services.posts_core.app:create_posts_core_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]`.
- [ ] **Step 4: Run, confirm pass**, then full suite `uv run pytest -q`. Verify the compose file still parses: `docker compose -f docker-compose.yml -f docker-compose.microservices.yml config >/dev/null`.
- [ ] **Step 5: Commit** -- `git commit -m "propagate trace id across gateway feed-svc and posts-core"`

---

## Task 3: demonstrate and stage docs

**Files:**
- Create: `docs/stages/stage-05c-plumbing.md` (lesson), `docs/stages/stage-05c-findings.md` (evidence)
- Modify: `README.md` (stage-05c paragraph, move the `(current)` marker to 05c), `docs/course/README.md` (add the 05c row)

**Interfaces:**
- Consumes: everything above; the `microservices` compose profile with posts-core now on the wrapper app.

- [ ] **Step 1: Run the demo live** against the profile: make one external `GET /feed` request through the gateway, then grep each service's logs (`docker compose ... logs gateway feed-svc posts-core`) for the trace id and show the SAME trace id appears in all three, so one request is followable end to end. Show a second request gets a different trace id. Show that passing an incoming `traceparent` (e.g. `curl -H "traceparent: 00-<id>-<span>-01"`) makes that id appear across all hops (client-originated trace). Capture real output. If the live demo cannot run, write the findings from the Task 2 propagation test output and label clearly.
- [ ] **Step 2: Write `stage-05c-findings.md`** in the stage-05b-findings shape: `## Setup`, numbered `## Part N` (one request, one trace id across three services; a second request, a different id; a client-supplied trace id reused), `## Reading these together` table, `## Reproducing this` ending in teardown. Numbers illustrative.
- [ ] **Step 3: Write `stage-05c-plumbing.md`** (lesson): why a client needs a single entrypoint (the gateway) instead of knowing every service URL; what service discovery is and the env-registry-vs-real-registry (DNS/Consul/k8s) spectrum; why a request crossing services is un-debuggable without a shared id, and how a propagated trace id fixes it; spans vs trace id (one trace, many spans) at a glance; `## Decision rules` (one entrypoint; resolve services by name not hardcoded URL; propagate a trace id through every hop and log it); `## Known limits` (this is a hand-rolled single-header trace, not full OpenTelemetry spans/context-propagation/exporters; the env registry is not a real discovery system; no sampling/collector/visualization -- all named as the production step).
- [ ] **Step 4: README + course index** -- stage-05c paragraph in the stage-05b shape, move `(current)` to 05c; add the 05c row (tag `stage-05c-plumbing`, lesson/findings links) to `docs/course/README.md`.
- [ ] **Step 5: Full suite** `uv run pytest -q`, confirm green, then **Commit** -- `git commit -m "stage-05c plumbing findings and docs"`

---

## Self-review notes

- **Spec coverage:** 5.4 (finding each other, a gateway, tracing) = Task 1 (trace lib) + Task 2 (propagation across all three services, discovery registry, gateway promoted) + Task 3 (demo/docs). OpenTelemetry, real discovery, sampling/collectors are named in the lesson, not built.
- **Type consistency:** `TRACEPARENT_HEADER`, `generate_traceparent()`, `parse_trace_id()`, `current_trace_id()`, `TraceMiddleware(service=...)`, `propagation_header(trace_id)`, `discovery.resolve(service)`, `create_posts_core_app()` are named identically across Tasks 1-2 and the compose command.
- **Review Focus coverage:** stable-id-across-hops (Task 2 propagation test), mint-when-absent / reuse-incoming (Tasks 1+2), no behavior regression (Task 2 guard test), posts-core wrapper leaves monolith intact (Task 2/3), discovery total+env-driven (Task 2). All pinned.
- **Monolith/other-service preservation:** `src/echo` untouched (posts-core tracing via the wrapper only); the trace/discovery additions change no response body or status, only a forwarded header and logs; the 05a/05b behavior (saga, breaker, auth) is intact.
- **Proportion:** steps carry the traceparent format, the middleware contract, and the propagation/resolve signatures, not full bodies; the wiring is described by where the header is forwarded and the middleware installed.
