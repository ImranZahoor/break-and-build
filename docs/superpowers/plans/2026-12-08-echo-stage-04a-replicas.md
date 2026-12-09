# Echo Stage 04a: Read Replicas and Stale Reads Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a Postgres read replica, route reads to it and writes to the primary, show the stale-read break that replication lag causes (you post and do not see your own post), and fix it with read-your-writes routing.

**Architecture:** The data tier is the heart of the course, and this is its first sub-stage. Echo has run on one Postgres since stage 01. Here we add a streaming read replica: the primary takes writes, the replica serves reads, which spreads read load off the primary. The catch, which is the teaching payload, is replication lag: a read sent to the replica right after a write to the primary can miss that write. We make read routing pluggable so the single-database behavior is preserved by default and the replica (and its lag) is opt-in, then we fix read-your-writes by routing a user's own immediate reads back to the primary.

**Tech Stack:** Stage 03 stack plus a Postgres streaming replica (a primary and a replica service in compose). The app gains a read engine alongside its write engine. No new Python runtime dependency beyond what SQLAlchemy and asyncpg already provide.

**Spec:** `docs/2026-12-07-practical-system-design-course-design.md` (Module 4, topics 4a.1 and 4a.2). Builds on tag `stage-03-horizontal`.

## Global Constraints

- Build on `stage-03-horizontal`. This sub-stage is read replicas and stale reads only. Do NOT add caching, queues, sharding, or the concurrency fix for the Drops race (those are later sub-stages 4b, 4c, 4d, 4e).
- Preserve every prior deliberate assumption and backend. The naive Drops race stays. The pluggable session and media backends stay. The horizontal profile stays working.
- **Read routing is pluggable and defaults to primary-only.** With no replica configured (no `REPLICA_DATABASE_URL`), reads and writes both go to the primary exactly as before, so every existing test stays green and single-database runs are unchanged. The replica, and its lag, is opt-in.
- Writes always go to the primary. Never write to the replica.
- Local only via docker compose. Python 3.12 via uv.
- Commit style (hard requirement): short, plain, human subjects. NO `Co-Authored-By`. NO "Generated with Claude"/"created by Claude". No fluff, no scare quotes, no em-dashes or en-dashes, in commit messages AND in doc prose.
- Ends on git tag `stage-04a-replicas` (created by the controller after the final review, not inside a task).

## Review Focus

- **Writes never hit the replica.** A write routed to the read engine is a correctness bug; verify writes use the primary engine only. *(Task 2)*
- **Default preserves single-database behavior.** With no replica configured, reads go to the primary and all prior tests pass. *(Task 2)*
- **Read-your-writes actually routes to primary.** After a user writes, that user's immediate read must be served by the primary, not the lagging replica. A test must prove the routing, not just assert it. *(Task 3)*
- **The replica is genuinely read-only / streaming.** A write to the primary becomes visible on the replica; the replica rejects writes. *(Task 1)*
- **Lag is demonstrated, not asserted.** The findings must show a real stale read against the replica before the fix. *(Task 4)*

---

## File Structure

- `docker-compose.yml` (and/or an override) plus any Postgres config files under `ops/` for the primary and replica.
- `src/echo/config.py` for the replica URL setting.
- `src/echo/db.py` for the read engine and the read/write session dependencies.
- `src/echo/routers/*.py` where read endpoints adopt the read session and read-your-writes is applied.
- `tests/test_read_routing.py` for routing tests.
- `docs/stages/stage-04a-replicas.md`, `docs/stages/stage-04a-findings.md`, `README.md`.

---

## Task 1: Postgres primary and streaming read replica

**Files:**
- Modify: `docker-compose.yml` (or an override), add `ops/` Postgres config as needed

**Interfaces:** none in app code. Produces a running primary and a replica that streams from it.

- [ ] **Step 1: Add a read replica** of the Postgres primary in compose, using streaming replication. You may use a replication-capable Postgres image with replication environment variables, or configure a primary (wal settings, a replication user) and a replica initialized from it. The existing `db` service is the primary; add a `db-replica` service.
- [ ] **Step 2: Verify replication works** end to end: write a row to the primary and read it back from the replica after a moment, and confirm the replica rejects a direct write (it is read-only). Capture the exact commands and output in your report.
- [ ] **Step 3: Confirm the default app still boots** against the primary unchanged (the app does not use the replica yet).
- [ ] **Step 4: Commit** — `git commit -m "add postgres read replica"`

---

## Task 2: Route reads to the replica, writes to the primary

**Files:**
- Modify: `src/echo/config.py`, `src/echo/db.py`, `src/echo/main.py`, read-only route handlers in `src/echo/routers/`
- Test: `tests/test_read_routing.py`

**Interfaces:**
- Consumes: the existing `build_engine`/engine and `get_session` from stage 02/03.
- Produces:
  - `Settings` gains `replica_database_url: str | None = None`. When unset, reads use the primary.
  - A read engine built from the replica URL when set, alongside the existing write engine. A `get_read_session` dependency (replica when configured, else primary) and the existing session dependency for writes.
  - Read-only endpoints (the feed, GET of posts/drops, /me lookups) use the read session. All writes keep the write session on the primary. Writes must never use the read engine.

- [ ] **Step 1: Write the failing tests** — `tests/test_read_routing.py`

```python
async def test_reads_use_replica_engine_when_configured():
    # with a replica URL set, a read session binds to the read engine
    ...
async def test_writes_always_use_primary_engine():
    # a write path uses the primary engine even when a replica is configured
    ...
async def test_default_without_replica_uses_primary_for_reads():
    # no replica configured: read session is the primary
    ...
```

- [ ] **Step 2: Run to verify they fail** — FAIL.
- [ ] **Step 3: Implement** the read engine, the settings, the read/write session dependencies, and switch read-only endpoints to the read session. Keep writes on the primary. Preserve default behavior when no replica is set.
- [ ] **Step 4: Run to verify they pass**, then the full suite (default single-database path keeps every existing test green).
- [ ] **Step 5: Commit** — `git commit -m "route reads to the replica and writes to the primary"`

---

## Task 3: The stale-read break and the read-your-writes fix

**Files:**
- Modify: `src/echo/routers/` (apply read-your-writes to a user's own immediate reads), `src/echo/db.py` if a routing helper is needed
- Test: `tests/test_read_your_writes.py`

**Interfaces:**
- Consumes: the read/write session dependencies from Task 2.
- Produces: read-your-writes routing so that a user's read immediately after their own write is served by the primary (not the lagging replica). Pick a clear mechanism: route the author's own reads to the primary for a short window after a write, or route a specific read-after-write path to the primary. Keep other users' reads on the replica.

- [ ] **Step 1: Write the failing test** — `tests/test_read_your_writes.py`

```python
async def test_author_reads_own_fresh_write_from_primary():
    # after a user creates a post, that user's immediate feed/read is served by the primary engine
    # (prove the routing: the fresh write is visible, and the engine used is the primary)
    ...
async def test_other_users_still_read_from_replica():
    # a different user's read still uses the replica engine
    ...
```

- [ ] **Step 2: Run to verify they fail** — FAIL.
- [ ] **Step 3: Implement** read-your-writes routing for the author's own fresh reads, leaving other reads on the replica.
- [ ] **Step 4: Run to verify they pass**, then the full suite.
- [ ] **Step 5: Commit** — `git commit -m "add read your writes routing to avoid stale self reads"`

---

## Task 4: Demonstrate the lag, write the stage docs

**Files:**
- Create: `docs/stages/stage-04a-replicas.md`, `docs/stages/stage-04a-findings.md`
- Modify: `README.md`

**Interfaces:** none (demonstration + documentation).

- [ ] **Step 1: Demonstrate the stale read** against the real replica, best-effort and documented: with reads routed to the replica and read-your-writes turned off, write a post to the primary and immediately read the feed from the replica, and show the post is missing until the replica catches up. Then show read-your-writes serving the fresh write correctly. Capture commands and output. If lag is too fast to catch cleanly, document the procedure and whatever you observed (you can widen the window by adding replica delay if the image supports it).
- [ ] **Step 2: Write `docs/stages/stage-04a-findings.md`** — the stale read shown before the fix, the read routing, and the fix, numbers labeled illustrative.
- [ ] **Step 3: Write `docs/stages/stage-04a-replicas.md`** — what a read replica buys (read load spread, redundancy), the lag tradeoff, read-your-writes, and the decision rules (route reads to replicas when read-heavy, keep writes on the primary, special-case read-after-write).
- [ ] **Step 4: Extend `README.md`** stage map with stage 04a.
- [ ] **Step 5: Confirm the full suite is green**, then commit — `git commit -m "stage-04a replicas findings and docs"`

---

## Self-Review

**1. Spec coverage.** Implements Module 4 topics 4a.1 (read replicas take read load, Tasks 1-2) and 4a.2 (stale reads and read-your-writes, Tasks 3-4). The connection-pool-under-a-slow-query beat (4a.3) is deliberately deferred to a follow-on so this sub-stage stays focused and shippable.

**2. Step scan.** Code steps name files, settings, and the read/write session interfaces; the lag demonstration is explicitly best-effort and documented. Test steps name the routing behavior asserted.

**3. Type consistency.** `replica_database_url`, the read engine, and the read/write session dependencies are defined once in Task 2 and consumed in Task 3 and the routers.

**4. Review Focus.** Writes-never-hit-replica and default-preserves-primary have tests in Task 2; read-your-writes routing has a test in Task 3; replica-is-streaming is verified in Task 1; lag-is-demonstrated is Task 4.

**5. Proportion.** Four tasks for a real sub-stage (replication infra plus routing plus the lag fix). Interfaces and test intents, not implementations.
