# Echo Stage 04e (Sharding) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Split the user/post keyspace across N database shards behind a pluggable consistent-hashing router (default unsharded), use the feed's cross-shard join as the headline break, and resolve it with scatter-gather plus the already-built fan-out-on-write timeline, then demonstrate data skew (hot shard) and the cost of resharding.

**Architecture:** A `ShardRouter` (new `src/echo/sharding.py`) built from a list of shard DSNs selects a shard per integer key (user id) via a consistent-hash ring with virtual nodes. With the DSN list empty (the default) the router is in unsharded mode and hands back the existing primary sessionmaker for every key, so all prior behavior and tests are byte-for-byte unchanged. When sharded, `create_post` and single-user reads route by author/user id; the feed, which joins the follow graph against posts across shards, is read by scatter-gather (followee ids from the requester's shard, then posts fanned across shards and merged in the app), with fan-out-on-write (stage 4c) named as the production answer that avoids the scatter entirely.

**Tech Stack:** Python 3.12 (uv), FastAPI, SQLAlchemy 2.0 async + asyncpg, Postgres (multiple logical shards via extra compose services), hashlib for the ring, pytest-asyncio, Docker Compose.

**Spec:** docs/2026-12-07-practical-system-design-course-design.md (Module 4, rows 4e.1 and 4e.2, and §7.1 which lists data skew/resharding as staged breaks and consistent-hashing math as a 4e deep-dive)

## Global Constraints

- Build on stage-04d-concurrency (branch `build/stage-04e` is stacked on `build/stage-04d`). Sharding ONLY; this is the last data-tier sub-stage.
- PLUGGABLE and DEFAULT UNSHARDED: `shard_database_urls` defaults to an empty list, which means single-database. In unsharded mode the router returns the existing primary engine's sessionmaker for every key, so `create_post`, the feed, and every pre-4e test behave exactly as today. A non-empty list of N DSNs activates real sharding.
- Shard by user identity: `User.id` for user-owned rows, `Post.author_id` for posts (co-locating a user's posts with the user on the same shard index). The shard key is the integer id; routing is consistent-hashing on that id.
- The feed break is the teaching payload, not a regression to hide: when sharded, the stage-01 single-DB `Post JOIN Follow` cannot span shards. The resolution built here is scatter-gather; the resolution NAMED (reusing stage 4c) is fan-out-on-write via the precomputed timeline. Do not silently keep the feed on one shard.
- Follows are sharded by `follower_id` (a user reads their own follow list from their own shard); likes by `user_id`. Cross-shard integrity (no real FKs across shards) is accepted and named, not enforced.
- No new Alembic migration (sharding is a routing concern, no schema change). Applying the existing migration chain to each shard DB is a documented repro/ops step, not an app code change to `alembic/env.py`.
- Preserve every prior assumption untouched: sessions/media/cache pluggable, replicas + read-your-writes, statement timeout, fanout/queue/outbox, the drops claim strategies, the horizontal profile. The primary/replica axis is independent of the new shard axis.
- COMMIT STYLE + DOC PROSE: short plain lowercase subjects; NO Co-Authored-By; NO Claude attribution; no em-dashes/en-dashes/scare quotes/fluff.
- Ends on tag stage-04e-sharding (controller creates after final review).

## Review Focus

- **Unsharded default is byte-identical:** with `shard_database_urls=[]`, `create_post`, the feed, and single-user reads use the existing primary engine and every pre-4e test passes unmodified. Pinned in Task 2.
- **Routing is deterministic and total:** every key maps to exactly one shard; the same key always maps to the same shard within a fixed shard set. Pinned in Task 1.
- **Consistent hashing bounds movement:** going from N to N+1 shards relocates roughly 1/(N+1) of keys under the ring, versus nearly all keys under naive modulo. The contrast is the resharding lesson and must be demonstrated, not asserted hand-wavily. Pinned in Task 1 and Task 4.
- **Scatter-gather feed is correct:** the sharded feed returns the same set and order (created_at desc, id desc, limit) of posts a single-DB feed would, assembled from per-shard queries. Pinned in Task 3.
- **No cross-shard write assumed atomic:** a write routes to exactly one shard; nothing in the sharded path assumes a transaction spanning shards. Named in docs, checked in Task 2/3 that no code opens one transaction across two shard sessions.

---

## Task 1: ShardRouter and consistent-hash ring (pure logic, default unsharded)

**Files:**
- Modify: `src/echo/config.py` (add `shard_database_urls`)
- Create: `src/echo/sharding.py`
- Test: `tests/test_sharding.py`

**Interfaces:**
- Consumes: `Settings`, `AsyncEngine`/`async_sessionmaker` from sqlalchemy, the existing `build_engine` from `echo.db`.
- Produces in `src/echo/sharding.py`:
  - `class ShardRouter`:
    - `__init__(self, shard_dsns: list[str], unsharded_factory: async_sessionmaker)` — when `shard_dsns` is empty, store `unsharded_factory` and mark unsharded; else build one `AsyncEngine` + `async_sessionmaker(expire_on_commit=False)` per DSN and build the hash ring.
    - `def shard_index_for(self, key: int) -> int` — the consistent-hash ring lookup; returns `0` always in unsharded mode (single logical shard).
    - `def sessionmaker_for(self, key: int) -> async_sessionmaker` — the unsharded factory in unsharded mode, else the sessionmaker for `shard_index_for(key)`.
    - `def all_sessionmakers(self) -> list[async_sessionmaker]` — every shard's sessionmaker (the unsharded factory as a single-element list when unsharded); this is what the scatter-gather feed iterates.
    - `@property shard_count -> int`.
    - `async def dispose(self) -> None` — dispose shard engines (no-op in unsharded mode; it does not own the primary engine).
  - `def make_shard_router(settings: Settings) -> ShardRouter` — mirrors `make_fanout_redis`'s shape: reads `settings.shard_database_urls`, passes `echo.db.async_session_factory` as the unsharded factory.
  - `def get_shard_router(request: Request) -> ShardRouter` — `return request.app.state.shard_router`.
  - Ring internals (module-private): `_hash(s: str) -> int` (stable 32-bit from `hashlib.blake2b(s.encode(), digest_size=8)`), `V = 150` virtual nodes per shard, a sorted list of `(ring_hash, shard_index)` built from `f"{index}#{v}"` for each shard and vnode; `shard_index_for` hashes the key and binary-searches the first ring point `>= h` (wraparound to the first). Document in a one-line comment why virtual nodes (even distribution + bounded movement).
  - `def keys_moved_fraction(old_count: int, new_count: int, sample_keys: Iterable[int]) -> float` — helper used by tests/docs: builds a ring for `old_count` and one for `new_count`, returns the fraction of `sample_keys` whose owning shard index changes. Also `def modulo_moved_fraction(old_count, new_count, sample_keys) -> float` using `key % n` for the contrast.

- [ ] **Step 1: Write failing tests** (`tests/test_sharding.py`, no DB needed for the ring tests):
  - `test_unsharded_router_uses_primary_for_every_key`: `ShardRouter([], factory)` returns `factory` from `sessionmaker_for(any key)`, `shard_count == 1`, `all_sessionmakers() == [factory]`.
  - `test_shard_index_is_deterministic`: with 4 fake DSNs, `shard_index_for(k)` returns the same index across repeated calls and across two routers built from the same DSN list.
  - `test_distribution_roughly_even`: hash 10_000 sequential keys across 4 shards; each shard gets within, say, 0.6x..1.4x of the even share (loose bound; virtual nodes make this hold).
  - `test_consistent_hashing_moves_bounded_fraction`: `keys_moved_fraction(4, 5, range(10_000))` is below ~0.35 (expected ~1/5=0.2 plus ring noise), while `modulo_moved_fraction(4, 5, range(10_000))` is above ~0.7. The CONTRAST is the assertion (consistent-hash movement is a fraction of modulo's).
  - `test_sessionmaker_for_maps_to_shard_index`: with fake per-shard factories, `sessionmaker_for(k)` is the factory at `shard_index_for(k)`.
  Use fake DSNs that never connect (the ring and routing are pure; only Task 2 opens real connections). For `sessionmaker_for` mapping, you may construct the router with real `create_async_engine` on the test Postgres DSN repeated with different schema translate maps, OR assert index-level mapping without connecting; keep Step-1 tests connection-free where possible.

- [ ] **Step 2: Run, confirm fail** — `uv run pytest tests/test_sharding.py -v`.

- [ ] **Step 3: Add the setting** to `config.py` (after the drops settings), comment in house style (no em-dashes):
```python
shard_database_urls: list[str] = Field(default_factory=list)
```
Comment: empty default means single database -- every query uses the existing primary/replica engines unchanged, so every pre-4e test is unaffected; a non-empty list of N DSNs activates ShardRouter (see sharding.py), which routes user-keyed rows to a shard by consistent hashing; see docs/stages/stage-04e-sharding.md.

- [ ] **Step 4: Implement `sharding.py`** per the Interfaces. The ring must be deterministic given the DSN list order.

- [ ] **Step 5: Run** — `uv run pytest tests/test_sharding.py -v` then `uv run pytest -q`. Expected: all pass, full suite unchanged count + new tests.

- [ ] **Step 6: Commit** — `git commit -m "add shard router with consistent hashing"`

---

## Task 2: Route user/post writes and single-user reads through the router

**Files:**
- Modify: `src/echo/main.py` (wire `app.state.shard_router`, dispose on shutdown if a lifespan exists; else wire at create_app like other make_*)
- Modify: `src/echo/routers/posts.py` (route `create_post` and the single-user/post reads by key)
- Modify: `tests/conftest.py` (add a `shards` fixture: N committed schemas acting as shards + a router over them, mirroring `pg_schema`)
- Test: `tests/test_sharding_routing.py`

**Interfaces:**
- Consumes: `ShardRouter`, `get_shard_router`, `make_shard_router` from Task 1; the `pg_schema` pattern in conftest.
- Produces: `create_post` writing to `router.sessionmaker_for(author_id)`; a `shards` test fixture yielding a `ShardRouter` over N committed schemas plus a way to open a session per shard index.

- [ ] **Step 1: Write failing tests** (`tests/test_sharding_routing.py`, uses the new `shards` fixture, real Postgres):
  - `test_post_lands_on_author_shard`: with a 3-shard router, create a post for author X directly through `router.sessionmaker_for(X)`; assert the post row exists in the schema at `shard_index_for(X)` and does NOT exist in the other shards' schemas.
  - `test_unsharded_create_post_unchanged`: through the normal `client`/`as_user` fixture (unsharded), POST /posts still returns 201 and the post is readable by GET /posts/{id} exactly as before (this is really a guard that the wiring did not change default behavior; the existing posts tests also cover it).
  Expected: FAIL (routing not wired).

- [ ] **Step 2: Add the `shards` fixture** to `conftest.py`: like `pg_schema` but creates `n` committed schemas, builds a `ShardRouter` whose per-shard sessionmakers each bind to one schema (via `create_async_engine(..., execution_options={"schema_translate_map": {None: schema_i}})`), yields `(router, schemas)`, and drops all schemas + disposes all engines on teardown. Keep it independent of the unsharded `db_session`.

- [ ] **Step 3: Wire the router** in `main.create_app`: `from echo.sharding import make_shard_router`; `app.state.shard_router = make_shard_router(get_settings())`.

- [ ] **Step 4: Route `create_post`** through the shard router by `author_id` (the current user's id). In unsharded mode `sessionmaker_for` returns the primary factory, so behavior is unchanged; the route must still work via the normal dependency in unsharded mode. Decide the cleanest wiring: `create_post` takes `router = Depends(get_shard_router)` and `user = Depends(current_user)`, opens `async with router.sessionmaker_for(user.id)() as db:` for the write, OR keeps `Depends(get_session)` when unsharded. Prefer: always go through the router (unsharded returns the same primary factory), so there is one code path. Keep `GET /posts/{id}` reading from the shard that owns its author when sharded; if the id alone does not reveal the author, read the post by scatter or document that single-post reads key off author (acceptable: `GET /posts/{id}` may scatter in sharded mode, or the demo reads a user's own posts which are on the user's shard). Keep single-post read simple and correct; the implementer picks the least-surprising approach and notes it.

- [ ] **Step 5: Run** — `uv run pytest tests/test_sharding_routing.py -v` then `uv run pytest -q`. Expected: all pass, prior posts tests unchanged.

- [ ] **Step 6: Commit** — `git commit -m "route post writes through the shard router"`

---

## Task 3: The feed break and the scatter-gather read

**Files:**
- Modify: `src/echo/routers/social.py` (sharded feed path) or a new `src/echo/feed.py` helper
- Test: `tests/test_sharding_feed.py`

**Interfaces:**
- Consumes: `ShardRouter.all_sessionmakers`, `sessionmaker_for`, the `shards` fixture, `Follow`/`Post` models.
- Produces: a sharded feed read that returns the same posts as the single-DB join.

- [ ] **Step 1: Write failing tests** (`tests/test_sharding_feed.py`, `shards` fixture): build a 3-shard world where user U follows A, B, C who are deliberately hashed onto different shards; insert posts by A, B, C on their own shards and U's follow rows on U's shard; run the sharded feed for U; assert it returns exactly A, B, C's posts in created_at-desc, id-desc order, respecting `limit`. A second test asserts the single-DB join and the scatter-gather produce the same ordered ids for the same data (equivalence), by also building the same rows in one schema and comparing. Expected: FAIL.

- [ ] **Step 2: Run, confirm fail** — `uv run pytest tests/test_sharding_feed.py -v`.

- [ ] **Step 3: Implement the sharded feed**: read U's followee ids from U's own shard (follows are sharded by follower_id), then query each shard for posts whose `author_id` is in the followee set that the shard owns (or query all shards and filter), merge the results in Python, sort by (created_at desc, id desc), apply `limit`. Gate on sharded mode: when unsharded (`shard_count == 1`), keep the existing single `Post JOIN Follow` query exactly as today. Keep the scatter bounded (query each shard once, not per-followee). Document that fan-out-on-write (stage 4c timeline) is the production path that avoids this scatter entirely.

- [ ] **Step 4: Run** — `uv run pytest tests/test_sharding_feed.py -v` then `uv run pytest -q`. Expected: all pass; the unsharded feed path and its existing tests unchanged.

- [ ] **Step 5: Commit** — `git commit -m "add scatter gather feed for sharded mode"`

---

## Task 4: Data skew (hot shard) and resharding movement

**Files:**
- Modify: `src/echo/sharding.py` (a `shard_load(router, counts)` or `rows_per_shard` helper if useful; otherwise tests use `shard_index_for` directly)
- Test: `tests/test_sharding_skew.py`

**Interfaces:**
- Consumes: Task 1's ring and `keys_moved_fraction`/`modulo_moved_fraction`.
- Produces: demonstrations (as tests) of a hot shard under skewed keys and of resharding movement.

- [ ] **Step 1: Write failing/then-passing tests** (`tests/test_sharding_skew.py`, no DB needed):
  - `test_skewed_keys_create_a_hot_shard`: feed a skewed key distribution (e.g. 80 percent of rows belong to a handful of power-user ids) through `shard_index_for`; assert one shard holds a disproportionate share (a hot shard), demonstrating that sharding spreads keys, not load, when the key distribution itself is skewed. Tie it to the celebrity/hot-key idea from 4b.
  - `test_adding_a_shard_moves_bounded_keys_consistent_vs_modulo`: reuse Task 1's helpers to assert the consistent-hash movement from N to N+1 is a small fraction and far below modulo's, over a realistic key sample. (This may overlap Task 1's contrast test; here frame it explicitly as the resharding cost demonstration with a comment mapping it to 4e.2.)
  These are deterministic pure-function tests.

- [ ] **Step 2: Run** — `uv run pytest tests/test_sharding_skew.py -v`. Implement any small helper needed in `sharding.py`.

- [ ] **Step 3: Run full** — `uv run pytest -q`. Expected: all pass.

- [ ] **Step 4: Commit** — `git commit -m "demonstrate hot shard skew and resharding movement"`

---

## Task 5: Demonstrate, compose shards, and stage docs

**Files:**
- Modify: `docker-compose.yml` (add `db-shard-0`, `db-shard-1`, `db-shard-2` services on free ports 5445/5446/5447, plain postgres:16-alpine with own volumes + healthchecks, in the style of the `db` block)
- Create: `docs/stages/stage-04e-sharding.md` (lesson), `docs/stages/stage-04e-findings.md` (evidence)
- Modify: `README.md` (stage-04e paragraph, moving the "(current)" marker from 04d to 04e)
- Optional: `scripts/shard_migrate.py` (apply `create_all`/migrations to each shard DSN) only if it makes the live demo reproducible; otherwise document the per-shard migration step in the findings.

**Interfaces:**
- Consumes: everything above; the new compose shard services.

- [ ] **Step 1: Run the demos live** against the compose shards (`docker compose up -d db-shard-0 db-shard-1 db-shard-2`), with the app run under `SHARD_DATABASE_URLS` set to the three shard DSNs. Apply the schema to each shard first (document how). Capture real output for:
  1. **Routing:** create posts for several users, show each post landing on exactly the shard `shard_index_for(author_id)` predicts (query each shard's `posts` with `psql`).
  2. **The feed break:** show that the stage-01 single-DB join cannot answer a cross-shard feed, and that the scatter-gather feed returns the correct merged result; name fan-out-on-write as the production answer.
  3. **Hot shard:** load a skewed distribution and show one shard's row count dominating.
  4. **Resharding:** add a fourth shard and show (via the helper / a short script) the fraction of keys that would move under consistent hashing versus modulo.

- [ ] **Step 2: Write `stage-04e-findings.md`** in the stage-04d-findings shape: `## Setup` -> numbered `## Part N` with real commands/output -> `## Reading these together` table -> `## Reproducing this` (ending in cleanup: stop and remove the shard containers). Mark exact numbers illustrative.

- [ ] **Step 3: Write `stage-04e-sharding.md`** in the stage-04d lesson shape: `##` sections for splitting data and choosing a shard key (why user id; co-locating posts with authors; what a bad shard key costs), the feed join breaking and the two resolutions (scatter-gather here, fan-out-on-write from 4c as the real answer), data skew / hot shards (tie to 4b hot keys), and resharding with consistent hashing (the movement math, virtual nodes). End with `## Decision rules` and `## Known limits` (no cross-shard transactions or FKs; single-post reads; replication is per-shard and out of scope; this is one dimension of partitioning, range vs hash named).

- [ ] **Step 4: README** — add the stage-04e paragraph and move the current marker, matching the stage-04d entry shape and prose rules.

- [ ] **Step 5: Full suite** — `uv run pytest -q`. Expected: green.

- [ ] **Step 6: Commit** — `git commit -m "stage-04e sharding findings and docs"`

---

## Self-review notes

- **Spec coverage:** 4e.1 (shard key selection, splitting across machines) = Tasks 1-2 + the lesson doc; 4e.2 (data skew/hot shard + resharding) = Task 4 + the findings/lesson; consistent-hashing deep-dive = Task 1's ring + helpers. The feed-join break and scatter-gather/fan-out resolution (the user-chosen headline) = Task 3.
- **Type consistency:** `ShardRouter` / `make_shard_router` / `get_shard_router` / `shard_index_for` / `sessionmaker_for` / `all_sessionmakers` are named identically across Tasks 1-4 and the main wiring. `shards` fixture is the Task 2/3 test harness.
- **Default-off everywhere:** empty `shard_database_urls` keeps the primary engine and every pre-4e test green; this is the load-bearing constraint and every task preserves it.
- **Proportion:** code steps carry signatures and the ring algorithm note, not full bodies; the scatter-gather is described by its inputs/outputs and ordering contract, not transcribed.
- **Known risk called out:** the feed cross-shard join is the central design hazard; Task 3 owns it, and the plan forbids silently keeping the feed single-shard.
