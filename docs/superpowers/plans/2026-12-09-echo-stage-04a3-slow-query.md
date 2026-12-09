# Echo Stage 04a.3: Slow Queries and Connection Pool Exhaustion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Show that a slow query holds a pooled database connection and, under load, starves the whole app, then bound it with a statement timeout so a slow query cannot freeze everything. Introduce Toxiproxy as the fault-injection tool used to make queries slow on demand.

**Architecture:** This is the last beat of the 4a group. The connection pool has a fixed number of connections; a query holds one for its entire duration. A slow query therefore holds a connection longer, and enough slow queries check out every connection in the pool, after which even fast requests cannot get a connection and time out. The whole app freezes behind a few slow queries. We reproduce the slowness with Toxiproxy (a proxy between the app and Postgres that can inject latency on demand), then add a configurable statement timeout so Postgres cancels a query that runs too long and releases its connection back to the pool. The timeout defaults to off so existing behavior is unchanged.

**Tech Stack:** Stage 04a stack plus Toxiproxy (a fault-injection proxy, added to compose). The app gains a configurable Postgres statement timeout via connect settings. No new Python runtime dependency required for the timeout; Toxiproxy is driven by its own CLI/API.

**Spec:** `docs/2026-12-07-practical-system-design-course-design.md` (Module 4, topic 4a.3). Builds on tag `stage-04a-replicas`.

## Global Constraints

- Build on `stage-04a-replicas`. This beat is slow queries and pool exhaustion only. Do NOT add caching, queues, sharding, or the Drops race fix.
- Preserve every prior assumption and backend (naive Drops race, pluggable sessions/media, replicas and read-your-writes, horizontal profile).
- **The statement timeout is configurable and defaults to off (0 = no timeout), so existing behavior and all prior tests are unchanged.** The fix is opt-in.
- Toxiproxy is a demo/fault-injection tool, wired so the app can be pointed through it for demonstrations. The default run path does NOT go through Toxiproxy.
- Local only via docker compose. Python 3.12 via uv.
- Commit style (hard requirement): short, plain, human subjects. NO `Co-Authored-By`. NO "Generated with Claude"/"created by Claude". No fluff, no scare quotes, no em-dashes or en-dashes, in commit messages AND in doc prose.
- Ends on git tag `stage-04a3-slow-query` (created by the controller after the final review, not inside a task).

## Review Focus

- **Default-off timeout preserves behavior.** With the statement timeout unset (0), queries are never cancelled and every prior test passes. *(Task 2)*
- **A query over the timeout is actually cancelled and its connection released.** Not left hanging; the pool recovers. A test must show a too-long query raises/cancels rather than blocking forever. *(Task 2)*
- **Toxiproxy wiring does not break the normal path.** With no toxic injected, the app works identically whether or not it routes through Toxiproxy. *(Task 1)*
- **The pool-exhaustion demo is real.** The findings must show fast requests actually failing while slow queries hold the pool, before the fix. *(Task 3)*

---

## File Structure

- `docker-compose.yml` (and/or an override) for the Toxiproxy service and a documented way to route the app's DB traffic through it.
- `src/echo/config.py` for the statement-timeout setting.
- `src/echo/db.py` for applying the statement timeout to connections.
- `tests/test_statement_timeout.py`.
- `docs/stages/stage-04a3-slow-query.md`, `docs/stages/stage-04a3-findings.md`, `README.md`.

---

## Task 1: Add Toxiproxy and a way to make database queries slow

**Files:**
- Modify: `docker-compose.yml` (or an override), `.env.example`, `README.md` (brief run note)

**Interfaces:** none in app code. Produces a Toxiproxy service proxying the primary Postgres, and a documented way to point the app's `DATABASE_URL` through it for demos.

- [ ] **Step 1: Add a `toxiproxy` service** to compose and configure a proxy that forwards to the primary `db` (listen on a port, upstream `db:5432`). Document how to point the app at the proxy (set `DATABASE_URL` to the toxiproxy listener) for fault-injection demos. The default app run stays direct to `db`.
- [ ] **Step 2: Verify the normal path through the proxy** (no toxic) works: the app connects and serves normally when routed through Toxiproxy.
- [ ] **Step 3: Verify latency injection works**: add a latency toxic via the Toxiproxy CLI/API and show queries slow down, then remove it. Capture the exact commands in your report.
- [ ] **Step 4: Commit** — `git commit -m "add toxiproxy for database fault injection"`

---

## Task 2: A configurable statement timeout so a slow query cannot hold a connection forever

**Files:**
- Modify: `src/echo/config.py`, `src/echo/db.py`
- Test: `tests/test_statement_timeout.py`

**Interfaces:**
- Consumes: the existing engine construction in `build_engine`/`build_read_engine`.
- Produces: `Settings` gains `db_statement_timeout_ms: int = 0` (0 means no timeout, validated non-negative). When non-zero, both the primary and read engines apply a Postgres `statement_timeout` to their connections (via asyncpg `server_settings` / connect options), so any query running longer than the bound is cancelled by Postgres and its connection is returned to the pool.

- [ ] **Step 1: Write the failing tests** — `tests/test_statement_timeout.py`

```python
async def test_statement_timeout_cancels_a_too_long_query():
    # with a small statement_timeout configured, a deliberately slow query
    # (e.g. SELECT pg_sleep(...)) is cancelled and raises, rather than blocking
    ...
async def test_default_zero_timeout_does_not_cancel():
    # with the default (0), a slow query runs to completion (no cancellation)
    ...
```

- [ ] **Step 2: Run to verify they fail** — FAIL.
- [ ] **Step 3: Implement** the setting (validated non-negative) and apply the statement timeout to the engine connections when non-zero. Preserve default-off behavior.
- [ ] **Step 4: Run to verify they pass**, then the full suite (default-off path keeps every existing test green).
- [ ] **Step 5: Commit** — `git commit -m "add configurable statement timeout"`

---

## Task 3: Demonstrate pool exhaustion, write the stage docs

**Files:**
- Create: `docs/stages/stage-04a3-slow-query.md`, `docs/stages/stage-04a3-findings.md`
- Modify: `README.md`

**Interfaces:** none (demonstration + documentation).

- [ ] **Step 1: Demonstrate pool exhaustion from slow queries**, best-effort and documented: route the app through Toxiproxy, inject latency so queries are slow, drive concurrent requests (Locust or a simple concurrent curl loop) up to and past the pool size, and show that requests start timing out or erroring because the pool is exhausted, including fast endpoints that should have been quick. Capture commands and output.
- [ ] **Step 2: Show the fix**: set a statement timeout and show that a stuck query is cancelled (that request errors) but the pool recovers and the rest of the app keeps serving, rather than everything freezing. Capture the contrast.
- [ ] **Step 3: Write `docs/stages/stage-04a3-findings.md`** — the exhaustion before, the bounded behavior after, numbers labeled illustrative.
- [ ] **Step 4: Write `docs/stages/stage-04a3-slow-query.md`** — why a slow query is a pool problem (a query holds a connection for its whole duration), the statement-timeout fix and its tradeoff (you kill slow queries rather than letting them freeze the app), and the decision rules (bound query time, keep slow work off the request path, size the pool against expected query time). Note that a timeout is a blast-radius limiter, not a cure for a genuinely slow query.
- [ ] **Step 5: Extend `README.md`** stage map with stage 04a.3, then confirm the full suite is green and commit — `git commit -m "stage-04a3 slow query findings and docs"`

---

## Self-Review

**1. Spec coverage.** Implements Module 4 topic 4a.3 (a slow query holds connections and starves the pool, reproduced with Toxiproxy, bounded with a statement timeout). Completes the 4a group.

**2. Step scan.** Code steps name files, the setting, and the engine wiring; the exhaustion demo is explicitly best-effort and documented. Test steps name the cancellation behavior asserted.

**3. Type consistency.** `db_statement_timeout_ms` is defined once in Task 2 and applied in both engines; Toxiproxy wiring names are consistent across compose, `.env.example`, and the docs.

**4. Review Focus.** Default-off preservation and the cancel-and-release behavior have tests in Task 2; Toxiproxy-normal-path is verified in Task 1; real exhaustion is Task 3.

**5. Proportion.** Three tasks for a focused beat (fault-injection tool, the timeout fix, the demonstration). Interfaces and test intents, not implementations.
