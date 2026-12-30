# Echo Stage 05b (Circuit breaker) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop a slow or down posts-core from dragging feed-svc down with it, by putting a bounded timeout and a hand-rolled circuit breaker (closed/open/half-open) with a degraded fallback around feed-svc's synchronous hydrate call to posts-core.

**Architecture:** A new pure `CircuitBreaker` (in `services/feed_svc/circuit.py`) tracks consecutive failures and trips open after a threshold, fast-failing for a reset window before allowing a half-open trial. feed-svc's `GET /feed` calls posts-core's hydrate endpoint with a bounded httpx timeout, routed through the breaker; on a timeout, a connection error, or an open breaker, it returns a DEGRADED feed (the timeline post ids as `{"id": id, "degraded": true}` stubs, HTTP 200) instead of hanging or 500ing, so the feed survives posts-core being unreachable and recovers automatically when it comes back.

**Tech Stack:** Python 3.12 (uv), FastAPI, httpx, redis.asyncio, pytest-asyncio. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-30-echo-module-05-microservices-design.md` (Module 5, topic 5.3)

## Global Constraints

- Build on stage-05a (branch `build/module-05`, stacked). Circuit breaker / resilience ONLY.
- The monolith and all its code stay untouched; all 146 existing tests pass unmodified. Only `services/feed_svc/` and its tests change (plus docs). Do NOT modify `src/echo`, posts-core, the gateway, the relay, or the feed-worker.
- feed-svc stays graph-free: no `echo.models`/`echo.db`/`Follow`/Postgres. The breaker is pure in-process logic.
- The HEALTHY path is behavior-preserving: when posts-core responds normally, `GET /feed` returns exactly what stage-05a returned (full hydrated posts, in timeline order, no `degraded` key). The degraded shape appears ONLY on failure/open.
- The breaker is in-process per feed-svc instance (teaching scale); a shared/distributed breaker for multiple instances is NAMED in the docs, not built.
- COMMIT STYLE + DOC PROSE: short lowercase subjects; NO Co-Authored-By; NO Claude attribution; no em-dashes/en-dashes/scare quotes/fluff.
- Ends on tag `stage-05b-circuit-breaker` (controller creates after final review).

## Review Focus

- **A hanging posts-core must not hang feed-svc:** the hydrate call has a bounded timeout, so a slow posts-core fails fast rather than tying up the feed request. Pinned in Task 2.
- **The breaker opens and fast-fails:** after N consecutive hydrate failures the breaker is open and subsequent feed reads skip the posts-core call entirely (no call attempted) and return degraded immediately. Pinned in Task 1 (logic) and Task 2 (wired).
- **Automatic recovery:** after the reset window the breaker goes half-open, a trial call succeeds, and the breaker closes so full hydration resumes with no manual intervention. Pinned in Task 1 and Task 2.
- **Degraded is graceful, not an error:** on failure/open, `GET /feed` returns 200 with stub items (ids preserved, `degraded: true`), never a 500 or a hang. Pinned in Task 2.
- **Healthy path unchanged:** with posts-core healthy, the response is identical to stage-05a (no degraded marker). Pinned in Task 2.

---

## Task 1: the CircuitBreaker (pure logic)

**Files:**
- Create: `services/feed_svc/circuit.py`
- Test: `tests/services/test_circuit_breaker.py`

**Interfaces:**
- Produces in `services/feed_svc/circuit.py`:
  - `class CircuitBreaker` with `__init__(self, fail_threshold: int, reset_seconds: float, now: Callable[[], float] = time.monotonic)` (the `now` clock is injectable so tests control time without sleeping).
  - `def allow(self) -> bool` -- True if a call may proceed. Closed: always True. Open: True only once `reset_seconds` have elapsed since opening (which transitions it to half-open and permits a single trial); otherwise False. Half-open: False while a trial is outstanding (one trial at a time).
  - `def record_success(self) -> None` -- resets the failure count; a success in half-open closes the breaker.
  - `def record_failure(self) -> None` -- increments consecutive failures; reaching `fail_threshold` opens the breaker (stamping the open time); a failure in half-open re-opens it (new open time).
  - `@property def state(self) -> str` -- `"closed"` | `"open"` | `"half_open"` (for logging/assertions).

- [ ] **Step 1: Write failing tests** (`tests/services/test_circuit_breaker.py`, inject a fake clock -- a small mutable `[t]` closure or a settable attribute):
  - `test_closed_allows_until_threshold`: a fresh breaker (`fail_threshold=3`) allows; after 3 `record_failure` it is `open` and `allow()` is False.
  - `test_consecutive_reset_by_success`: 2 failures then a success then 2 failures stays closed (counts consecutive, not total).
  - `test_open_fast_fails_until_reset`: once open, `allow()` is False until the fake clock advances past `reset_seconds`; then `allow()` returns True once and `state == "half_open"`.
  - `test_half_open_success_closes`: in half-open, `record_success` -> `state == "closed"` and `allow()` True again.
  - `test_half_open_failure_reopens`: in half-open, `record_failure` -> `state == "open"` and `allow()` False until another full reset window.
- [ ] **Step 2: Run, confirm fail** -- `uv run pytest tests/services/test_circuit_breaker.py -v`.
- [ ] **Step 3: Implement `CircuitBreaker`** per the interface. In-process, no I/O, clock via `self._now()`.
- [ ] **Step 4: Run, confirm pass**, then full suite `uv run pytest -q` (146 + new).
- [ ] **Step 5: Commit** -- `git commit -m "add circuit breaker for feed hydrate"`

---

## Task 2: wire timeout + breaker + degraded fallback into the feed read

**Files:**
- Modify: `services/feed_svc/app.py` (the hydrate call), `services/feed_svc/config.py` (timeout + breaker settings)
- Test: `tests/services/test_feed_svc_degraded.py`

**Interfaces:**
- Consumes: `CircuitBreaker` from Task 1; the existing `create_feed_app`, `get_redis`/`get_http` deps, `read_timeline`.
- Produces: `GET /feed` wrapped with timeout + breaker + degraded fallback. A breaker instance on `app.state.breaker` (overridable by tests). New `config.py` values `HYDRATE_TIMEOUT_SECONDS` (default 2.0), `BREAKER_FAIL_THRESHOLD` (default 5), `BREAKER_RESET_SECONDS` (default 10.0).

- [ ] **Step 1: Write failing tests** (`tests/services/test_feed_svc_degraded.py`; fakeredis timeline + an injectable httpx stub/mock for the hydrate call; override `app.state.breaker` with a low `fail_threshold` for speed):
  - `test_healthy_feed_unchanged`: posts-core stub returns the posts; `GET /feed` returns the full hydrated posts in timeline order with NO `degraded` key (identical to stage-05a).
  - `test_hydrate_timeout_returns_degraded`: the stub delays past `HYDRATE_TIMEOUT_SECONDS` (or raises `httpx.TimeoutException`); `GET /feed` returns 200 with stub items `{"id": <id>, "degraded": true}` for each timeline id, in order, and records a breaker failure.
  - `test_breaker_opens_and_fast_fails`: with `fail_threshold` small, enough failing hydrate calls open the breaker; the NEXT `GET /feed` returns degraded WITHOUT calling the hydrate stub at all (assert the stub's call count did not increase).
  - `test_breaker_recovers_half_open_to_closed`: after the reset window (advance the injected breaker clock), a `GET /feed` makes a trial call; with the stub now healthy it returns full hydrated posts and the breaker is closed again.
  - `test_connect_error_returns_degraded`: the stub raises `httpx.ConnectError`; `GET /feed` is degraded 200, not a 500.
- [ ] **Step 2: Run, confirm fail.**
- [ ] **Step 3: Implement the wiring.** Add the config values. In `create_feed_app`, build `app.state.breaker = CircuitBreaker(BREAKER_FAIL_THRESHOLD, BREAKER_RESET_SECONDS)` and give the httpx client (or the per-call `post`) a `timeout=HYDRATE_TIMEOUT_SECONDS`. In `get_feed`, after reading the timeline ids: if `not breaker.allow()`, return the degraded stubs immediately (no call). Else `try` the hydrate `post` (with timeout) + `raise_for_status()`; on success `breaker.record_success()` and return the hydrated posts as today; on `httpx.HTTPError`/`TimeoutException`/`ConnectError`/non-2xx `breaker.record_failure()` and return the degraded stubs. Degraded stub shape: `[{"id": post_id, "degraded": True} for post_id in ids]`. Keep the 401 (missing header) and empty-timeline (`[]`) paths exactly as they are.
- [ ] **Step 4: Run, confirm pass**, then full suite `uv run pytest -q`.
- [ ] **Step 5: Commit** -- `git commit -m "degrade feed when posts-core is unavailable"`

---

## Task 3: demonstrate and stage docs

**Files:**
- Create: `docs/stages/stage-05b-circuit-breaker.md` (lesson), `docs/stages/stage-05b-findings.md` (evidence)
- Modify: `README.md` (stage-05b paragraph, move the `(current)` marker to 05b), `docs/course/README.md` (add the 05b row)
- Possibly modify: `tests/services/test_split_integration.py` is NOT changed; if a cross-service degraded integration test adds value, put it in `tests/services/test_feed_svc_degraded.py` (Task 2) instead.

**Interfaces:**
- Consumes: everything above; the existing `microservices` compose profile.

- [ ] **Step 1: Run the demo live** against the `microservices` profile (`docker compose -f docker-compose.yml -f docker-compose.microservices.yml up -d ...`): with a warm feed, STOP posts-core (`docker compose ... stop posts-core`), then `GET /feed` through the gateway and show it returns promptly in degraded form (ids with `degraded: true`) instead of hanging; show repeated reads open the breaker (fast-fail, no call attempted, e.g. via feed-svc logs); then START posts-core and show the feed returns to fully hydrated after the reset window (recovery). Capture real output. If posts-core-down makes the gateway's hydrate unreachable in a way that obscures the demo, you may instead inject latency, but prefer the stop/start outage. If the live demo cannot run in this environment, write the findings from the Task 2 test output and label clearly what was run live vs from tests.
- [ ] **Step 2: Write `stage-05b-findings.md`** in the stage-05a-findings shape: `## Setup`, numbered `## Part N` (healthy baseline; posts-core down -> degraded, not hung; breaker opens -> fast-fail; recovery -> closed), `## Reading these together` table, `## Reproducing this` ending in cleanup. Numbers illustrative.
- [ ] **Step 3: Write `stage-05b-circuit-breaker.md`** (lesson): why a synchronous cross-service call needs a timeout (a slow dependency becomes your slowness, then your outage as workers pile up); the cascade; the circuit breaker's three states and what each does; the degraded fallback and why a partial/stale feed beats a hung or errored one; `## Decision rules` (timeout everything you call across the network; trip fast, recover automatically; degrade rather than fail); `## Known limits` (in-process breaker is per-instance; a shared breaker or a service mesh is the production step; bulkheads and retry-with-jitter named).
- [ ] **Step 4: README + course index** -- stage-05b paragraph in the stage-05a shape, move `(current)` to 05b; add the 05b row (tag `stage-05b-circuit-breaker`, lesson/findings links) to `docs/course/README.md`.
- [ ] **Step 5: Full suite** `uv run pytest -q`, confirm green, then **Commit** -- `git commit -m "stage-05b circuit breaker findings and docs"`

---

## Self-review notes

- **Spec coverage:** 5.3 (stop one slow service dragging down the rest) = Task 1 (breaker) + Task 2 (timeout + wiring + degraded fallback) + Task 3 (demo/docs). Bulkheads/retry-with-jitter and shared-breaker are named in the lesson, not built (spec says name the production tools).
- **Type consistency:** `CircuitBreaker(fail_threshold, reset_seconds, now)` with `allow()/record_success()/record_failure()/state` is used identically in Tasks 1-2; `app.state.breaker`, the degraded stub shape `{"id", "degraded"}`, and the three config values are named identically across Task 2 and Task 3.
- **Review Focus coverage:** hang-prevention (Task 2 timeout test), breaker opens/fast-fails (Tasks 1+2), auto-recovery (Tasks 1+2), degraded-is-200-not-error (Task 2), healthy-unchanged (Task 2). All pinned.
- **Proportion:** steps carry the breaker's state-transition contract and the exact degraded shape, not full bodies; the hydrate wiring is described by its try/except/branch behavior, not transcribed.
- **Monolith/other-service preservation:** only `services/feed_svc/` changes; posts-core, gateway, relay, feed-worker, and `src/echo` are untouched; the healthy feed path is behavior-identical to 05a.
