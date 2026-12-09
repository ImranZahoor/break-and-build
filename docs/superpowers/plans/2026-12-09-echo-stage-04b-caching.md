# Echo Stage 04b: Caching Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a read-through cache in front of a read-heavy path, then show and mitigate the classic cache failures: the stampede when a popular key expires, requests for missing keys that bypass the cache, and a mass expiry that overwhelms the database. Name the hot-key problem and why it is hard.

**Architecture:** Replicas (4a) spread read load across more machines; caching removes the read from the database entirely for data that is read far more than it changes. We put a cache-aside layer in Redis (already present from stage 03) in front of a hot read path, the single post fetch GET /posts/{id}. On a read we check the cache, return it on a hit, and on a miss we read the database, store the result, and return it. On a write we invalidate the key. The cache is pluggable and defaults to off, so existing behavior and all prior tests are unchanged. Then we introduce the failure modes with real demonstrations and add the standard mitigations: a short lock or single-flight for the stampede, negative caching for missing keys, and TTL jitter for mass expiry. The hot-key problem is named and discussed; it is the one that caching alone does not solve.

**Tech Stack:** Stage 04a.3 stack. Uses the existing Redis (added in stage 03 for sessions) as the cache store via `redis.asyncio`. Toxiproxy (from 04a.3) and Locust are available for the demonstrations.

**Spec:** `docs/2026-12-07-practical-system-design-course-design.md` (Module 4, topics 4b.1 through 4b.5). Builds on tag `stage-04a3-slow-query`.

## Global Constraints

- Build on `stage-04a3-slow-query`. This stage is caching only. Do NOT add queues, sharding, or the Drops race fix.
- Preserve every prior assumption and backend (naive Drops race, pluggable sessions/media, replicas and read-your-writes, statement timeout, horizontal profile).
- **Caching is pluggable and defaults to OFF** (no cache configured means every read goes to the database exactly as today), so existing behavior and all prior tests are unchanged. The cache is opt-in.
- A write must invalidate (or update) the cached value for the affected key, so the cache never serves data known to be stale after a write on the same instance.
- Local only via docker compose. Python 3.12 via uv.
- Commit style (hard requirement): short, plain, human subjects. NO `Co-Authored-By`. NO "Generated with Claude"/"created by Claude". No fluff, no scare quotes, no em-dashes or en-dashes, in commit messages AND in doc prose.
- Ends on git tag `stage-04b-caching` (created by the controller after the final review, not inside a task).

## Review Focus

- **Default-off preserves behavior.** With caching unconfigured, reads go straight to the database and all prior tests pass. *(Task 1)*
- **Writes invalidate the cache.** After a post is updated or deleted, a cached GET of that post must not serve the stale value. A test must prove invalidation. *(Task 1)*
- **A cache miss falls back correctly.** A miss reads the database, stores, and returns the right value; a Redis outage must not break the endpoint (fail open to the database). *(Task 1)*
- **The stampede mitigation actually bounds concurrent database hits** when a hot key expires under load. *(Task 2)*
- **Negative caching does not mask a later real value**, and a key that becomes real after being cached-negative is eventually served correctly. *(Task 3)*

---

## File Structure

- `src/echo/config.py` for the cache settings (enable/url, TTLs).
- `src/echo/cache.py` (new) for the cache-aside helper, single-flight, negative caching, and TTL jitter.
- `src/echo/routers/posts.py` where GET /posts/{id} reads through the cache and writes invalidate it.
- `src/echo/main.py` for wiring the cache into app state.
- `tests/test_cache.py`.
- `docs/stages/stage-04b-caching.md`, `docs/stages/stage-04b-findings.md`, `README.md`.

---

## Task 1: Cache-aside on the post fetch, with invalidation

**Files:**
- Create: `src/echo/cache.py`; Modify: `src/echo/config.py`, `src/echo/main.py`, `src/echo/routers/posts.py`
- Test: `tests/test_cache.py`

**Interfaces:**
- Consumes: the existing Redis client wiring pattern (from sessions), `get_read_session`.
- Produces:
  - `Settings` gains `cache_enabled: bool = False` (and reuses `redis_url`, plus `cache_ttl_seconds: int = 60`). Default off.
  - A cache object with async `get_or_set(key, loader, ttl)` (cache-aside: return cached, else call `loader`, store, return) and `invalidate(key)`. When caching is disabled, `get_or_set` just calls the loader (no cache), so behavior is unchanged.
  - A Redis outage during a cache op must fail open: log and fall back to the loader/database, never surface a 500 for a cache failure.
  - GET /posts/{id} reads through the cache (key like `post:{id}`); creating is not relevant, but any update/delete path for a post invalidates `post:{id}`. (If posts are immutable today, the test still proves invalidation via the cache object directly and via the like-count path if a post read includes it.)

- [ ] **Step 1: Write the failing tests** — `tests/test_cache.py`

```python
async def test_cache_miss_then_hit():
    # first get_or_set calls the loader; second returns cached without calling it
    ...
async def test_invalidate_forces_reload():
    # after invalidate, the loader is called again
    ...
async def test_disabled_cache_always_calls_loader():
    # cache_enabled=False: loader called every time
    ...
async def test_cache_fails_open_on_backend_error():
    # if the cache backend errors, get_or_set still returns the loader result
    ...
```

- [ ] **Step 2: Run to verify they fail** — FAIL.
- [ ] **Step 3: Implement** `cache.py`, the settings, wiring, and the read-through plus invalidation on the post path. Preserve default-off behavior and fail-open.
- [ ] **Step 4: Run to verify they pass**, then the full suite (default-off keeps every existing test green).
- [ ] **Step 5: Commit** — `git commit -m "add cache aside on post fetch with invalidation"`

---

## Task 2: The stampede, and bounding it with single-flight

**Files:**
- Modify: `src/echo/cache.py`
- Test: `tests/test_cache_stampede.py`

**Interfaces:**
- Produces: a single-flight (or short per-key lock) path in `get_or_set` so that when a hot key is missing or expired and many requests arrive at once, only one of them runs the loader (hits the database) and the rest wait for and reuse its result. Optionally combine with TTL jitter (see Task 3).

- [ ] **Step 1: Write the failing test** — `tests/test_cache_stampede.py`

```python
async def test_concurrent_misses_run_loader_once():
    # N concurrent get_or_set on the same cold key -> loader called once (or bounded), not N times
    ...
```

- [ ] **Step 2: Run to verify it fails** — FAIL (naive cache-aside calls the loader N times).
- [ ] **Step 3: Implement** single-flight / per-key lock in `get_or_set`.
- [ ] **Step 4: Run to verify it passes**, then the full suite.
- [ ] **Step 5: Commit** — `git commit -m "bound cache stampede with single flight"`

---

## Task 3: Missing keys and mass expiry: negative caching and TTL jitter

**Files:**
- Modify: `src/echo/cache.py`, `src/echo/routers/posts.py` (apply negative caching on a not-found read)
- Test: `tests/test_cache_negative.py`

**Interfaces:**
- Produces:
  - Negative caching: a read for a key that does not exist (a missing post) caches a short-lived "not found" marker so repeated requests for the same missing key do not all hit the database (cache penetration). A key that later becomes real is served correctly once the negative entry expires or is invalidated.
  - TTL jitter: cached entries get a small randomized spread on their TTL so a batch written together does not all expire at the same instant (cache avalanche). Expose/document the jitter.

- [ ] **Step 1: Write the failing tests** — `tests/test_cache_negative.py`

```python
async def test_missing_key_is_negatively_cached():
    # repeated gets for a missing key hit the loader once within the negative TTL
    ...
async def test_negative_entry_does_not_mask_a_later_real_value():
    # after the negative entry is invalidated/expired, a now-real value is returned
    ...
async def test_ttl_has_jitter():
    # two writes do not get identical absolute expiry (bounded spread)
    ...
```

- [ ] **Step 2: Run to verify they fail** — FAIL.
- [ ] **Step 3: Implement** negative caching and TTL jitter; apply negative caching to the not-found post read.
- [ ] **Step 4: Run to verify they pass**, then the full suite.
- [ ] **Step 5: Commit** — `git commit -m "add negative caching and ttl jitter"`

---

## Task 4: Demonstrate the cache and its failures, write the stage docs

**Files:**
- Create: `docs/stages/stage-04b-caching.md`, `docs/stages/stage-04b-findings.md`
- Modify: `README.md`

**Interfaces:** none (demonstration + documentation).

- [ ] **Step 1: Demonstrate**, best-effort and documented: with caching on, show a cache miss then hit on GET /posts/{id} (e.g. fewer database queries on the second read). Show the stampede: a hot key expiring under concurrent load causing a burst of database hits with naive caching, and the single-flight bounding it. Show negative caching on repeated missing-key requests. Capture commands and output; numbers labeled illustrative.
- [ ] **Step 2: Write `docs/stages/stage-04b-findings.md`** — the hit/miss, the stampede before and after, negative caching, numbers illustrative.
- [ ] **Step 3: Write `docs/stages/stage-04b-caching.md`** — cache-aside and why it is the default pattern; a short note on write-through and write-behind and when each fits; the failure modes (stampede, penetration, avalanche) and their mitigations (single-flight, negative caching, TTL jitter); the hot-key / celebrity problem named and why caching alone does not solve it (every request still lands on the one node holding that key); and the decision rules (cache what is read far more than it changes, always have an invalidation story, never let a cache failure take down the request path).
- [ ] **Step 4: Extend `README.md`** stage map with stage 04b, then confirm the full suite is green and commit — `git commit -m "stage-04b caching findings and docs"`

---

## Self-Review

**1. Spec coverage.** Implements Module 4 4b.1 (cache-aside, Task 1), 4b.2 (other patterns, documented in Task 4), 4b.3 (stampede + inconsistency, Task 2 + invalidation in Task 1), 4b.4 (hot keys, named/discussed in Task 4), 4b.5 (penetration + avalanche, Task 3).

**2. Step scan.** Code steps name files, settings, and the cache interface; the demonstration is explicitly best-effort and documented. Test steps name the behavior asserted.

**3. Type consistency.** The cache object's `get_or_set`/`invalidate` and the settings names are defined once in Task 1 and extended in Tasks 2 and 3.

**4. Review Focus.** Default-off, invalidation, miss-fallback and fail-open have tests in Task 1; stampede bounding in Task 2; negative caching correctness in Task 3.

**5. Proportion.** Four tasks for a five-beat caching stage, with hot keys as documented discussion rather than a forced code fix. Interfaces and test intents, not implementations.
