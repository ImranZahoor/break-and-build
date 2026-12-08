# Echo Stage 02: Vertical Scaling Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Evolve the Echo monolith through the vertical-scaling stage: make the database connection pool tunable, give the app and database a bigger-box configuration, and measure how far tuning pushes the stage-01 break back before a single-box ceiling reappears.

**Architecture:** Still one app process and one Postgres, unchanged in shape from stage 01. This stage changes configuration and resource sizing only: the SQLAlchemy pool becomes settings-driven (stage 01 shipped it at the library default of 5 + 10, which is exactly what exhausted first), Postgres gets more connections, and Docker Compose gets resource limits plus a bigger profile. The teaching point is that this buys headroom, not a solution, and ends at a single point of failure with a hard ceiling.

**Tech Stack:** Same as stage 01 (Python 3.12, FastAPI, SQLAlchemy async, asyncpg, Postgres, Docker Compose, Locust, Prometheus, Grafana). No new runtime dependencies.

**Spec:** `docs/2026-12-07-practical-system-design-course-design.md` (Module 2, Vertical scaling). Builds directly on tag `stage-01-monolith` and its findings in `docs/stages/stage-01-findings.md`.

## Global Constraints

- Build on `stage-01-monolith`. Do NOT add horizontal scaling, a second app instance, a load balancer, a cache, or a queue. Those are later stages. This stage is vertical only.
- Preserve the deliberate stage-01 assumptions (in-process sessions, local-disk media, naive Drops race). Do not fix them here.
- Defaults must preserve existing behavior: with no new env vars set, the app behaves exactly as stage 01 did (pool 5 + 10), so the stage-01 break is still reproducible for teaching.
- Local only via docker compose. No cloud.
- Python 3.12 via uv.
- Commit style (hard requirement): short, plain, human subjects. NO `Co-Authored-By`. NO "Generated with Claude"/"created by Claude". No fluff, no scare quotes, no em-dashes. Applies to commit messages AND to prose in docs.
- This plan ends on git tag `stage-02-vertical` (created by the controller after the final review, not inside a task).

## Review Focus

- **Invalid pool settings** (zero or negative `db_pool_size`) should fail fast at startup with a clear error, not silently create a broken engine. *(Task 1)*
- **Default-preserving behavior**: with no pool env vars set, the engine must use 5 + 10 so stage-01 reproduction still holds. *(Task 1)*
- **Compose still boots** with the new resource limits and raised `max_connections` on a normal laptop (limits must not be so low the app or db is OOM-killed on startup). *(Task 2)*
- **Findings honesty**: the stage-02 numbers must be labeled illustrative and must show both the headroom gained and the new ceiling, not a cherry-picked win. *(Task 3)*

---

## File Structure

- `src/echo/config.py` — add pool settings.
- `src/echo/db.py` — pass pool settings into `create_async_engine`.
- `tests/test_db_pool.py` — pool configuration tests.
- `docker-compose.yml` — resource limits, a bigger-box profile, raised Postgres `max_connections`.
- `.env.example` — document the small vs big knobs.
- `docs/stages/stage-02-vertical.md` — stage overview.
- `docs/stages/stage-02-findings.md` — measured comparison.
- `README.md` — extend the stage map.

---

## Task 1: Tunable connection pool

**Files:**
- Modify: `src/echo/config.py`, `src/echo/db.py`
- Test: `tests/test_db_pool.py`

**Interfaces:**
- Consumes: existing `Settings` (`config.py`), existing async engine construction (`db.py`).
- Produces: `Settings` gains `db_pool_size: int = 5`, `db_max_overflow: int = 10`, `db_pool_timeout: int = 30` (defaults equal stage-01 behavior). `db.py` passes `pool_size`, `max_overflow`, `pool_timeout` to `create_async_engine` from these settings. Invalid values (`db_pool_size <= 0`, `db_max_overflow < 0`, `db_pool_timeout <= 0`) raise a validation error at settings construction (Pydantic `Field(gt=...)`/`ge=...`).

- [ ] **Step 1: Write the failing tests** — `tests/test_db_pool.py`

```python
def test_engine_uses_pool_settings():
    # build an engine via the app factory / db module with custom settings
    # assert engine.pool.size() == configured size and overflow matches
    ...
def test_defaults_match_stage01():
    # with no overrides, pool_size == 5 and max_overflow == 10
    ...
def test_invalid_pool_size_rejected():
    # Settings(db_pool_size=0) raises ValidationError
    ...
```

- [ ] **Step 2: Run to verify they fail** — `uv run pytest tests/test_db_pool.py -v` → FAIL.
- [ ] **Step 3: Implement** the three settings with validation in `config.py`, and thread them into `create_async_engine` in `db.py`. Preserve current default behavior.
- [ ] **Step 4: Run to verify they pass**, then run the full suite once to confirm no regression.
- [ ] **Step 5: Commit** — `git commit -am "make db connection pool tunable"`

---

## Task 2: Bigger-box compose profile and Postgres connection limit

**Files:**
- Modify: `docker-compose.yml`, `.env.example`

**Interfaces:**
- Produces: resource limits (`cpus`/`memory`) on the `app` and `db` services representing a baseline box; a documented way to run a bigger box (either a compose profile/override or env-driven limits); Postgres started with a raised `max_connections` (via `command: postgres -c max_connections=...`) sized to accommodate the larger pool. `.env.example` documents the small-vs-big knobs (pool size, resource limits, max_connections) and how they relate.

- [ ] **Step 1: Add resource limits + the bigger-box path** to `docker-compose.yml`; raise Postgres `max_connections`.
- [ ] **Step 2: Document the knobs** in `.env.example`.
- [ ] **Step 3: Verify the stack boots** — `docker compose config` is valid, and `docker compose up -d db app` comes up healthy under the new limits; `curl /healthz` returns ok.
- [ ] **Step 4: Commit** — `git commit -am "add bigger-box compose profile and raise db connections"`

---

## Task 3: Measure the vertical ceiling, write the stage docs

**Files:**
- Create: `docs/stages/stage-02-vertical.md`, `docs/stages/stage-02-findings.md`
- Modify: `README.md`

**Interfaces:** none (measurement + documentation).

- [ ] **Step 1: Run the comparison** — with the full stack up, run the Locust scenario from stage 01 at (a) the stage-01 default pool and (b) the tuned bigger-box config. Capture RPS, p99, and error rate for each. This is best-effort + documented like stage-01: if a clean benchmark is not feasible, capture partial numbers and document the exact procedure.
- [ ] **Step 2: Write `docs/stages/stage-02-findings.md`** — the comparison, showing the pool-exhaustion break pushed back by tuning AND the new ceiling that appears (CPU, Postgres `max_connections`, or single-box saturation), with numbers labeled illustrative.
- [ ] **Step 3: Write `docs/stages/stage-02-vertical.md`** — what vertical scaling did here, the decision rule (vertical buys time, not a solution), and the single point of failure / hard ceiling that motivates horizontal scaling next.
- [ ] **Step 4: Extend `README.md`** stage map with stage 02.
- [ ] **Step 5: Confirm the suite is still green** — `uv run pytest -q`.
- [ ] **Step 6: Commit** — `git commit -am "stage-02 vertical scaling findings and docs"`

---

## Self-Review

**1. Spec coverage.** Implements Module 2: separate DB (already done in stage 01, noted in the stage doc), bigger box (Task 2), diminishing returns + SPOF + ceiling (Task 3 findings and stage doc), decision rule (Task 3 stage doc). The direct fix for the stage-01 break (connection pool) is Task 1.

**2. Step scan.** Each code step names a file and the exact settings/interfaces; the findings steps are explicitly best-effort measurement, labeled as such. No filler.

**3. Type consistency.** `db_pool_size` / `db_max_overflow` / `db_pool_timeout` are defined once in Task 1 and consumed in `db.py`; Task 2 references the same names in `.env.example`.

**4. Review Focus.** Invalid-pool and default-preserving cases have tests in Task 1; compose-boot and findings-honesty are verified in Tasks 2 and 3.

**5. Proportion.** This is a deliberately small stage (config + measurement). The plan is short because the change is small; the teaching value is the measured ceiling, not new code volume.
