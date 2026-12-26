# Echo Stage 04d (Concurrency) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Finally fix the Drops oversell race that every prior stage left naive on purpose, teaching the full concurrency-control toolkit (row locks, atomic conditional updates, unique constraints, deadlocks, distributed locks + fencing tokens) with the naive break kept reproducible behind a default-naive toggle.

**Architecture:** Extract the claim logic into a small service function selected by a `drop_claim_strategy` setting (`naive` default, plus `row_lock` and `atomic` fixes); the router maps domain errors to HTTP. Add a standalone Redis distributed-lock helper with a monotonic fencing token (`locking.py`) for the 4d.4 teaching payload, wired as its own demo rather than into the claim path. Concurrency is proven with a new Postgres multi-session test fixture (committed schema + drop, N independent connections) because the existing single-connection `db_session` cannot exercise real row contention.

**Tech Stack:** Python 3.12 (uv), FastAPI, SQLAlchemy 2.0 async + asyncpg, Postgres, redis.asyncio, fakeredis (tests), pytest-asyncio, Locust (load demo), Docker Compose.

**Spec:** docs/2026-12-07-practical-system-design-course-design.md (Module 4, rows 4d.1-4d.4, and §7.1 failure-mode coverage map)

## Global Constraints

- Build on stage-04c-queues (now in main). Concurrency control ONLY. No sharding (that is 4e).
- The oversell fix is PLUGGABLE and DEFAULT NAIVE: `drop_claim_strategy="naive"` reproduces the stage-01 raced check-then-act byte-for-byte, so every test written before this stage stays green and the live break is still recordable. `row_lock` and `atomic` are the opt-in fixes.
- The Redis distributed lock (`locking.py`) is DEFAULT OFF (`drop_lock_enabled=False`) and is NOT wired into the claim path. It is a standalone helper + demo for 4d.4 (distributed locking, fencing tokens, zombie writes). The lesson doc explains that for a single transactional database the DB-side fixes are correct and a distributed lock is for coordinating a non-transactional resource across servers.
- No schema migration. The capacity invariant is enforced in application strategy, not a new DB `CHECK` (a `CHECK (claimed_count <= capacity)` would turn the naive break from a silent oversell into a hard error and is therefore discussed in the doc, not added). The existing `DropClaim` composite PK `(drop_id, user_id)` is the live example of the unique-key method and stays as is.
- Preserve prior assumptions untouched: pluggable sessions/media/cache, replicas + read-your-writes, statement timeout, horizontal profile, fan-out/queue/outbox. Nothing outside the drops claim path and the new `locking.py` changes behavior.
- COMMIT STYLE + DOC PROSE: short plain human lowercase subjects; NO Co-Authored-By; NO Claude attribution; no em-dashes/en-dashes/scare quotes/fluff.
- Ends on tag stage-04d-concurrency (controller creates after final review).

## Review Focus

- **Concurrent claims at capacity (the whole point):** N simultaneous claimants on one capacity-C drop must yield exactly C successes under `row_lock` and `atomic`, and `claimed_count == C` with exactly C `DropClaim` rows. Pinned in Task 2's multi-session test.
- **Already-claimed under contention:** the same user racing two claims must still get exactly one success and a 409, under every strategy, with no second `DropClaim` row. The atomic path must treat a `DropClaim` PK unique-violation as "already claimed", not a 500. Pinned in Task 2.
- **Naive is unchanged:** with the default strategy, the sequential and auth tests from `tests/test_drops.py` must pass unmodified, and the naive path must still be able to oversell (proven deterministically by interleaving two sessions). Pinned in Task 1.
- **Fencing rejects the zombie write:** a holder whose lease expired and who returns with a stale (lower) fencing token must be rejected by the fenced resource after a newer holder has written. Pinned in Task 4.
- **Fix does not leak a transaction / connection:** each strategy commits exactly once on success and rolls back on the sold-out / already-claimed paths, leaving no dangling row-lock holding a connection. Pinned in Task 2's concurrency test (it would deadlock or hang if a lock were held past commit).

---

## Task 1: Claim service + strategy setting (naive preserved) + multi-session test fixture

**Files:**
- Modify: `src/echo/config.py` (add `drop_claim_strategy`)
- Create: `src/echo/drops_service.py` (claim logic + domain errors)
- Modify: `src/echo/routers/drops.py` (call the service, map domain errors to HTTP)
- Modify: `tests/conftest.py` (add `pg_schema` committed-schema multi-session fixture)
- Test: `tests/test_drops.py` (unchanged assertions still pass), `tests/test_drop_race.py` (new, the deterministic naive oversell)

**Interfaces:**
- Consumes: `Drop`, `DropClaim`, `User` from `echo.models`; `get_session` from `echo.db`; `current_user` from `echo.sessions`; `Settings.drop_claim_strategy`.
- Produces:
  - `src/echo/drops_service.py`:
    - `class ClaimError(Exception)` with subclasses `DropNotFound`, `AlreadyClaimed`, `SoldOut`.
    - `async def claim(db: AsyncSession, drop_id: int, user_id: int, strategy: str) -> Drop` — performs the claim per `strategy` ("naive" implemented here; "row_lock"/"atomic" raise `NotImplementedError` until Task 2 so this task's diff is honest) and returns the refreshed `Drop`, or raises a `ClaimError` subclass. Commits on success; does not commit on error.
  - `tests/conftest.py` new fixture `pg_schema` yielding `async def open_session() -> AsyncSession` factory plus a committed `Drop` id; see Step 1.

- [ ] **Step 1: Write the `pg_schema` fixture and the deterministic naive-race test (failing)**

Add to `tests/conftest.py` a fixture that creates a **committed** disposable schema (so other connections can see it), exposes a sessionmaker bound to fresh connections against that schema (`schema_translate_map={None: schema}`), and drops the schema on teardown. Unlike `db_session` it does not wrap the test in one outer transaction.

```python
@pytest_asyncio.fixture
async def pg_schema() -> AsyncIterator[tuple[async_sessionmaker, "Callable[[], Awaitable[None]]"]]:
    schema = f"test_{uuid.uuid4().hex[:12]}"
    engine = create_async_engine(settings.database_url)
    async with engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await conn.execution_options(schema_translate_map={None: schema})
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    # each returned session uses schema_translate_map via connect execution options
    ...
    try:
        yield maker, schema
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
```

The implementer decides the exact binding so that a session opened from `maker` routes to `schema` (bind the engine with `execution_options(schema_translate_map=...)` on `create_async_engine`). The DDL in the `engine.begin()` block commits, so rows committed by one session are visible to another.

Then `tests/test_drop_race.py::test_naive_strategy_oversells_under_interleave`: create a committed drop with `capacity=1`; open two independent sessions A and B; drive the naive lost update **deterministically by manual interleave** (no reliance on timing): with A and B each calling the read+check half, then each the insert+increment+commit half, in the order A-read, B-read, A-write, B-write. Assert both claims succeed and `claimed_count == 2 > capacity`. Expected: FAIL (service does not exist yet).

- [ ] **Step 2: Run it, confirm it fails** — `uv run pytest tests/test_drop_race.py -v`. Expected: ImportError / fail.

- [ ] **Step 3: Implement `drops_service.py` naive path + add the setting**

Add to `config.py`:
```python
# How POST /drops/{id}/claim guards capacity. "naive" is the stage-01
# raced check-then-act (read claimed_count, compare, insert+increment),
# kept as default so the oversell break stays reproducible for teaching
# and every pre-04d test is unchanged. "row_lock" takes a SELECT ... FOR
# UPDATE on the drop row first; "atomic" uses a single conditional UPDATE.
# See drops_service.py and docs/stages/stage-04d-concurrency.md.
drop_claim_strategy: Literal["naive", "row_lock", "atomic"] = "naive"
```
Implement `claim(...)` with the naive branch moving the exact current logic out of the router: `db.get(Drop)` (None -> `DropNotFound`), `db.get(DropClaim, (drop_id,user_id))` (not None -> `AlreadyClaimed`), `drop.claimed_count >= drop.capacity` -> `SoldOut`, else add `DropClaim`, `drop.claimed_count += 1`, commit, refresh, return. `row_lock`/`atomic` branches `raise NotImplementedError` for now.

To make the interleave test able to split read-check from write, structure the naive branch so the test can call it twice on two sessions in the required order (the test may call the service once per session; the determinism comes from ordering the two full calls so both read the committed `claimed_count==0` before either commits — achieved by opening both sessions, having each begin and SELECT first via a thin two-phase helper, OR by the test issuing the raw read/insert through the sessions directly to mirror the service). Implementer picks the cleanest honest approach that does not add production-only seams.

- [ ] **Step 4: Point the router at the service**

In `routers/drops.py` `claim_drop`, replace the inline logic with `await claim(db, drop_id, user.id, settings.drop_claim_strategy)` wrapped in a `try/except ClaimError` that maps `DropNotFound->404 "drop not found"`, `AlreadyClaimed->409 "already claimed"`, `SoldOut->409 "sold out"` (exact existing detail strings). Inject settings via the existing `get_settings` dependency. Keep `create_drop`/`get_drop` untouched. Update the module docstring: the race is now fixable and `drop_claim_strategy` selects the fix; naive stays the default.

- [ ] **Step 5: Run the full suite** — `uv run pytest -q`. Expected: all prior drops tests pass unchanged, new interleave test passes.

- [ ] **Step 6: Commit** — `git commit -m "extract drop claim into a strategy service"`

---

## Task 2: Row-lock and atomic fixes (close the oversell)

**Files:**
- Modify: `src/echo/drops_service.py` (implement `row_lock` and `atomic`)
- Test: `tests/test_drop_race.py` (concurrent no-oversell for both fixes; already-claimed race)

**Interfaces:**
- Consumes: `claim(...)`, `ClaimError` subclasses, the `pg_schema` fixture from Task 1.
- Produces: `row_lock` and `atomic` branches of `claim(...)` that cannot oversell under concurrency; same `ClaimError` contract.

- [ ] **Step 1: Write failing concurrency tests**

In `tests/test_drop_race.py`, parametrized over `strategy in ("row_lock", "atomic")`:
- `test_concurrent_claims_never_oversell`: committed drop `capacity=3`; fire `asyncio.gather` of 10 claims, each on its **own session from `pg_schema`** and its own user (10 committed users). Assert exactly 3 return a Drop and 7 raise `SoldOut`; reload and assert `claimed_count == 3` and exactly 3 `DropClaim` rows.
- `test_same_user_concurrent_double_claim`: committed drop `capacity=5`; same user fires 4 concurrent claims; assert exactly 1 success and 3 `AlreadyClaimed` (or a mix of `AlreadyClaimed`), `claimed_count == 1`, one `DropClaim` row. This pins that the atomic path converts a `DropClaim` PK `IntegrityError` into `AlreadyClaimed`.

Expected: FAIL (`NotImplementedError`).

- [ ] **Step 2: Run, confirm fail** — `uv run pytest tests/test_drop_race.py -v`.

- [ ] **Step 3: Implement `row_lock`**

`row_lock` branch: `SELECT ... FOR UPDATE` the drop row (`select(Drop).where(Drop.id==drop_id).with_for_update()`, `await db.scalar(...)`) -> None -> `DropNotFound`; then the same already-claimed check and capacity check and insert+increment as naive, but now serialized by the row lock; commit (releasing the lock), refresh, return. The already-claimed check still runs; on the same-user race the second concurrent transaction blocks on the row lock, then sees the first's committed `DropClaim` (or hits the PK on insert -> catch `IntegrityError` -> rollback -> `AlreadyClaimed`).

- [ ] **Step 4: Implement `atomic`**

`atomic` branch: first the existing-claim fast check is not enough under race, so attempt the insert and rely on the PK: `db.add(DropClaim(...))` then `await db.flush()` catching `IntegrityError` -> `await db.rollback()` -> `AlreadyClaimed`. Then a single conditional update:
```python
result = await db.execute(
    update(Drop)
    .where(Drop.id == drop_id, Drop.claimed_count < Drop.capacity)
    .values(claimed_count=Drop.claimed_count + 1)
)
if result.rowcount == 0:
    await db.rollback()           # undo the DropClaim insert
    # distinguish missing drop from sold out
    raise SoldOut or DropNotFound per a prior existence check
await db.commit()
```
Implementer resolves ordering so a missing drop is `DropNotFound` (do the `db.get(Drop)` existence check up front) and a real-but-full drop is `SoldOut`, and so the `DropClaim` insert and the counter update commit together (both in one transaction) — never a claim row without the increment. Return the reloaded drop.

- [ ] **Step 5: Run** — `uv run pytest tests/test_drop_race.py -v` then `uv run pytest -q`. Expected: all pass.

- [ ] **Step 6: Commit** — `git commit -m "add row lock and atomic claim strategies"`

---

## Task 3: Deadlock reproduction and consistent lock ordering (4d.3)

**Files:**
- Create: `src/echo/drops_service.py` helper `lock_drops(db, drop_ids)` (locks rows in ascending id order)
- Test: `tests/test_drop_deadlock.py`

**Interfaces:**
- Consumes: `pg_schema` fixture, `Drop`, `with_for_update`.
- Produces: `async def lock_drops(db: AsyncSession, drop_ids: Iterable[int]) -> list[Drop]` — locks the named drops with `FOR UPDATE` in ascending id order (the deadlock-avoiding discipline) and returns them.

- [ ] **Step 1: Write failing tests**

`tests/test_drop_deadlock.py`:
- `test_opposite_order_locking_deadlocks`: two committed drops A(id lower), B(id higher); two sessions; session 1 locks A then B, session 2 locks B then A, coordinated by an `asyncio.Barrier` so both hold their first lock before reaching for the second. Assert that one transaction raises a Postgres deadlock error (SQLAlchemy `DBAPIError` whose `orig` SQLSTATE is `40P01`), i.e. Postgres detects and aborts a victim. Catch and assert; the surviving transaction completes.
- `test_ordered_locking_does_not_deadlock`: both sessions call `lock_drops(db, [A,B])` (which sorts to ascending id) concurrently; assert both complete with no deadlock (the second simply waits for the first).

Expected: FAIL (`lock_drops` missing; and the opposite-order test needs the raw locking written inline in the test, so it may pass on its own once written — run to confirm the deadlock actually fires on this Postgres).

- [ ] **Step 2: Run, confirm the deadlock fires and ordered test fails** — `uv run pytest tests/test_drop_deadlock.py -v`.

- [ ] **Step 3: Implement `lock_drops`** — sort `drop_ids`, `SELECT ... FOR UPDATE` each (or one `WHERE id IN (...) ORDER BY id FOR UPDATE`), return the rows. One line of why in a docstring: consistent acquisition order is what prevents the cycle.

- [ ] **Step 4: Run** — `uv run pytest tests/test_drop_deadlock.py -v`. Expected: both pass (deadlock reproduced and caught; ordered path clean).

- [ ] **Step 5: Commit** — `git commit -m "demonstrate deadlock and ordered locking"`

---

## Task 4: Redis distributed lock with fencing token (4d.4)

**Files:**
- Modify: `src/echo/config.py` (`drop_lock_enabled`, `drop_lock_ttl_ms`)
- Create: `src/echo/locking.py`
- Test: `tests/test_locking.py` (fakeredis)

**Interfaces:**
- Consumes: `Settings`, `redis.asyncio.Redis`, `redis_url`.
- Produces in `src/echo/locking.py`:
  - `def make_drop_lock_redis(settings: Settings) -> Redis | None` — `Redis.from_url(settings.redis_url)` when `drop_lock_enabled`, else `None` (same shape as `make_fanout_redis`).
  - `def get_drop_lock_redis(request: Request) -> Redis | None` — reads `request.app.state.drop_lock_redis` (wired in `main.create_app` like the other `make_*`).
  - `class DropLock`: `async def acquire(self, key: str) -> int | None` (SET key token NX PX ttl; token from `INCR {key}:fence`; returns the fencing token on success, `None` if already held) and `async def release(self, key: str, token: int) -> bool` (Lua compare-value-and-del so only the holder releases).
  - `class FencedResource`: an in-memory guarded value with `def write(self, value, token: int) -> bool` that applies the write only if `token > self._highest_seen`, updating `_highest_seen`; a stale token returns `False` (the zombie write, rejected).

- [ ] **Step 1: Write failing tests** (`tests/test_locking.py`, fakeredis):
  - `test_acquire_returns_monotonic_fencing_tokens`: two acquires of the same key (release between) return strictly increasing tokens.
  - `test_acquire_blocks_second_holder_until_release`: while held, a second `acquire` returns `None`; after `release` with the right token it succeeds.
  - `test_release_requires_matching_token`: `release` with a wrong token returns `False` and does not free the lock.
  - `test_fencing_rejects_zombie_write`: holder #1 gets token t1, lease expires, holder #2 gets token t2>t1 and writes to a `FencedResource` (accepted), then holder #1 wakes and writes with t1 -> rejected (`write` returns `False`, value is holder #2's).
  - `test_make_drop_lock_redis_off_by_default`: `make_drop_lock_redis(Settings(... drop_lock_enabled=False))` returns `None` and opens no connection.

- [ ] **Step 2: Run, confirm fail** — `uv run pytest tests/test_locking.py -v`.

- [ ] **Step 3: Implement `locking.py`** and the two settings:
```python
# Single-node Redis distributed lock for coordinating work across app
# instances (see locking.py). Off by default and NOT in the claim path --
# for a single transactional database the row_lock/atomic strategies are
# the right fix; this is the teaching payload for 4d.4 (distributed locks,
# fencing tokens, zombie writes). drop_lock_ttl_ms is the lease length.
drop_lock_enabled: bool = False
drop_lock_ttl_ms: int = Field(default=10_000, gt=0)
```
Wire `app.state.drop_lock_redis = make_drop_lock_redis(settings)` in `main.create_app` alongside the existing `make_*` wiring.

- [ ] **Step 4: Run** — `uv run pytest tests/test_locking.py -v` then `uv run pytest -q`. Expected: all pass.

- [ ] **Step 5: Commit** — `git commit -m "add redis lock with fencing token for drops"`

---

## Task 5: Demonstrate and stage docs

**Files:**
- Create: `docs/stages/stage-04d-concurrency.md` (lesson), `docs/stages/stage-04d-findings.md` (evidence)
- Modify: `loadtests/locustfile.py` and/or `docker-compose.yml` only if needed to flip `DROP_CLAIM_STRATEGY` by env for the before/after demo
- Modify: `README.md` (stage-04d section, following the stage-04c paragraph shape)

**Interfaces:**
- Consumes: everything above; the Locust service that already hammers the claim endpoint.

- [ ] **Step 1: Run the demos live** against dockerized Postgres (`docker compose up -d db`), capturing real output:
  1. Oversell break: with `DROP_CLAIM_STRATEGY=naive`, drive concurrent claims (Locust or a concurrent-curl loop) at a low-capacity drop and show `claimed_count > capacity` / more successful claims than capacity.
  2. Fix: restart the app with `DROP_CLAIM_STRATEGY=atomic` (and separately `row_lock`), rerun, show exactly `capacity` claims succeed and the rest get 409 "sold out".
  3. Deadlock: show the `test_drop_deadlock.py` run (or a two-`psql` session transcript) reproducing `40P01` and the ordered-locking fix.
  4. Fencing: a short transcript (redis-cli or a python snippet via `locking.py`) showing two acquisitions, the monotonic tokens, and the stale-token write rejected.

- [ ] **Step 2: Write `stage-04d-findings.md`** in the stage-04c-findings shape: `## Setup` (exact env + commands), numbered `## Part N` per demo with fenced real commands and output, `## Reading these together` table, `## Reproducing this` (ending in cleanup). Mark exact numbers illustrative.

- [ ] **Step 3: Write `stage-04d-concurrency.md`** in the stage-04c-queues shape: `##` prose sections for the race (check-then-act / lost update / TOCTOU / double-booking), the fixes (optimistic conditional update vs pessimistic row lock vs unique constraint, with the existing `DropClaim` PK as the live unique-key example and a note on why we do not add a `CHECK` by default), deadlocks + livelocks + consistent lock ordering, and distributed locks + fencing tokens + zombie writes (with the honest single-node-Redis / Redlock caveat as reasoning). End with `## Decision rules` and `## Known limits`.

- [ ] **Step 4: README** — add the stage-04d paragraph (what it adds, the `DROP_CLAIM_STRATEGY` toggle default naive, `drop_lock_enabled` default off, the docs pointers), matching the stage-04c entry's shape and prose rules.

- [ ] **Step 5: Run the full suite once more** — `uv run pytest -q`. Expected: all green.

- [ ] **Step 6: Commit** — `git commit -m "stage-04d concurrency findings and docs"`

---

## Self-review notes

- **Spec coverage:** 4d.1 (lost updates/double-booking/TOCTOU) = Task 1 naive break + Task 2 fixes; 4d.2 (locks/transactions/unique keys) = Task 2 row_lock/atomic + the `DropClaim` PK discussion in Task 5; 4d.3 (deadlocks/livelocks) = Task 3; 4d.4 (distributed locks, fencing tokens, zombie writes) = Task 4 + Task 5 doc. All four rows covered.
- **Type consistency:** `claim(db, drop_id, user_id, strategy)` and `ClaimError`/`DropNotFound`/`AlreadyClaimed`/`SoldOut` are named identically across Tasks 1-2 and the router. `make_drop_lock_redis`/`get_drop_lock_redis`/`DropLock`/`FencedResource` match Task 4 and `main.create_app` wiring.
- **Proportion:** code steps carry signatures and the specific SQL/Redis calls, not full bodies, except where the exact SQL is the decision (the conditional UPDATE and the Lua release).
- **Default-off everywhere:** naive strategy and `drop_lock_enabled=False` keep all pre-04d behavior and tests intact; this is the stage's load-bearing constraint and every task preserves it.
