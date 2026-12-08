# Echo Stage 03: Horizontal Scaling Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Run multiple Echo instances behind a load balancer, make the break that exposes (random logout and missing images), then fix it by moving session state into Redis and media into shared object storage, and show the system now scales past the single-box ceiling.

**Architecture:** A reverse proxy (nginx) sits in front of several app replicas. The stage-01 assumptions that survived until now, in-process sessions and local-disk media, break the moment a second instance exists, because each piece of per-process state is invisible to the other instances. The fix is to externalize that state: sessions move to Redis, uploads move to an S3-compatible object store (MinIO). Both are made pluggable via a backend setting so the broken config (memory sessions, local media) stays runnable for teaching and the fixed config (redis, s3) is what the horizontal profile uses. The load balancer, Redis, and the object store are new shared dependencies and new single points of failure, which the stage documents.

**Tech Stack:** Stage 02 stack plus: nginx (reverse proxy), Redis (session store, via `redis.asyncio`), MinIO (S3-compatible object store, via an async S3 client such as `aioboto3`, or `boto3` run in a threadpool). Tests may use `fakeredis` for the session backend and a real MinIO (or `moto`) for the media backend.

**Spec:** `docs/2026-12-07-practical-system-design-course-design.md` (Module 3, Horizontal scaling). Builds on tag `stage-02-vertical`.

## Global Constraints

- Build on `stage-02-vertical`. This stage is horizontal scaling: a load balancer, multiple app instances, and externalized session + media state. Do NOT add read replicas, caching of DB reads, queues, sharding, or microservices, those are later stages.
- **Backends are pluggable and default to the broken-but-teachable config.** `session_backend` defaults to `memory` and `media_backend` defaults to `local`, so single-instance dev and the earlier stages still behave exactly as before and the break is reproducible on demand. The horizontal compose profile sets them to `redis` and `s3`. Never remove the memory/local backends.
- Preserve the deliberate naive Drops race (still unfixed, still a later stage).
- The media validation rules from stage 01 (image content-type 415, size limit 413, path/key traversal safety) must hold for BOTH backends.
- Local only via docker compose. Python 3.12 via uv.
- Commit style (hard requirement): short, plain, human subjects. NO `Co-Authored-By`. NO "Generated with Claude"/"created by Claude". No fluff, no scare quotes, no em-dashes or en-dashes, in commit messages AND in doc prose.
- Ends on git tag `stage-03-horizontal` (created by the controller after the final review, not inside a task).

## Review Focus

- **Session created on one instance must be valid on another** when `session_backend=redis`, that is the whole point; a test must prove cross-instance visibility, not just single-store round-trip. *(Task 2)*
- **Media uploaded through one instance must be retrievable through another** when `media_backend=s3`. *(Task 3)*
- **The break must be real with the default backends**: with memory sessions and local media across two instances, a logged-in user is intermittently logged out and an uploaded image 404s from the other instance. The findings must show this, not assert it. *(Task 1, Task 4)*
- **Validation parity**: non-image upload still 415 and oversized still 413 under the s3 backend, and no key-traversal escape is possible against the object store. *(Task 3)*
- **Backend selection is safe**: an unknown backend value fails fast at startup with a clear error, not a confusing runtime failure on the first request. *(Task 2, Task 3)*

---

## File Structure

- `docker-compose.yml` and/or a `docker-compose.horizontal.yml` override, plus `ops/nginx.conf` — the load balancer and multi-instance topology.
- `src/echo/config.py` — backend selection settings (session_backend, redis_url, media_backend, s3_* ).
- `src/echo/sessions.py` — SessionStore interface + in-memory and Redis implementations + a factory.
- `src/echo/media.py` — MediaStore interface + local-disk and S3 implementations + a factory; validation stays here.
- `src/echo/main.py` — wire the chosen session and media stores into `app.state`.
- `src/echo/routers/*.py` — call the stores through their interfaces (minimal changes).
- `tests/test_sessions_backend.py`, `tests/test_media_backend.py` — backend tests.
- `docs/stages/stage-03-horizontal.md`, `docs/stages/stage-03-findings.md`, `README.md`.

---

## Task 1: Load balancer and multiple instances, show the break

**Files:**
- Create: `ops/nginx.conf`, a horizontal compose path (override file or profile in `docker-compose.yml`)
- Create: `docs/stages/stage-03-findings.md` (the "before" section)

**Interfaces:** none in code (topology + demonstration). The app is run unchanged with the stage-default backends (memory sessions, local media).

- [ ] **Step 1: Add an nginx reverse proxy** in front of multiple `app` replicas (use compose `--scale app=N` or several app services; nginx upstream round-robins). Keep the single-instance path working too.
- [ ] **Step 2: Bring up the horizontal topology** (nginx + 2+ app instances + db) with the default memory/local backends.
- [ ] **Step 3: Demonstrate the break** against the load balancer: log in, then show that repeated requests intermittently return 401 (session only exists on one instance), and that an uploaded image returns 404 when a later request lands on a different instance. Capture the exact commands and the observed behavior.
- [ ] **Step 4: Write `docs/stages/stage-03-findings.md`** "before" section documenting the break with the real observations, explaining the root cause: per-process state (sessions in memory, files on local disk) is invisible to other instances. Label any numbers illustrative.
- [ ] **Step 5: Commit** — `git commit -m "add load balancer and show the horizontal break"`

---

## Task 2: Stateless sessions via a pluggable Redis backend

**Files:**
- Modify: `src/echo/config.py`, `src/echo/sessions.py`, `src/echo/main.py`, `src/echo/routers/auth.py` (if call signatures change), `docker-compose.yml`
- Test: `tests/test_sessions_backend.py`

**Interfaces:**
- Consumes: existing `current_user` and the `echo_session` cookie flow (stage 01).
- Produces:
  - `Settings` gains `session_backend: str = "memory"` (validated to be one of `memory`/`redis`, unknown rejected at construction) and `redis_url: str` (sensible default for the compose `redis` service).
  - A `SessionStore` interface (Protocol or ABC) with async `create(user_id: int) -> str`, `get(token: str) -> int | None`, `delete(token: str) -> None`. Two implementations: `InMemorySessionStore` (the stage-01 dict, adapted to the async interface) and `RedisSessionStore` (backed by `redis.asyncio`, token to user_id, with a TTL).
  - `make_session_store(settings) -> SessionStore` factory; `create_app()` sets `app.state.session_store` from it. `current_user`, login, and logout call the store through the interface.
  - A `redis` service in the horizontal compose path; the horizontal profile sets `SESSION_BACKEND=redis`.

- [ ] **Step 1: Write the failing tests** — `tests/test_sessions_backend.py`

```python
async def test_redis_session_visible_across_store_instances():
    # two RedisSessionStore instances against the same redis (fakeredis ok)
    # token created via store A is resolvable via store B -> cross-instance visibility
    ...
async def test_memory_backend_still_works():
    ...
async def test_unknown_session_backend_rejected():
    # Settings(session_backend="bogus") raises ValidationError
    ...
```

- [ ] **Step 2: Run to verify they fail** — FAIL.
- [ ] **Step 3: Implement** the interface, both stores, the factory, settings (with validation), and wire into `main.py`; adapt `auth.py`/`current_user` to the async store interface. Add redis to compose.
- [ ] **Step 4: Run to verify they pass**, then the full suite (the default memory backend must keep every existing auth test green).
- [ ] **Step 5: Commit** — `git commit -m "make sessions stateless with a pluggable redis backend"`

---

## Task 3: Shared media via a pluggable object-store backend

**Files:**
- Modify: `src/echo/config.py`, `src/echo/media.py`, `src/echo/main.py`, `src/echo/routers/posts.py` (store calls), `docker-compose.yml`
- Test: `tests/test_media_backend.py`

**Interfaces:**
- Consumes: the stage-01 media validation (image type 415, size 413, traversal safety) and the `POST /posts` / `GET /media/{path}` endpoints.
- Produces:
  - `Settings` gains `media_backend: str = "local"` (validated `local`/`s3`, unknown rejected) and `s3_endpoint_url`/`s3_bucket`/`s3_access_key`/`s3_secret_key`/`s3_region` (defaults for the compose MinIO service).
  - A `MediaStore` interface with async `save(validated_bytes, content_type) -> key` and a way to serve by key (stream/open). Two implementations: `LocalDiskMediaStore` (stage-01 behavior) and `S3MediaStore` (MinIO/S3). The image-type, size, and key-safety checks live above the store and apply to both backends.
  - `make_media_store(settings)` factory; wired into `app.state`; `posts.py` saves and serves through the interface. With `s3`, `GET /media/{path}` serves the object by streaming it from the store (so all instances serve the same bytes).
  - A `minio` service in the horizontal compose path; the horizontal profile sets `MEDIA_BACKEND=s3`.

- [ ] **Step 1: Write the failing tests** — `tests/test_media_backend.py`

```python
async def test_s3_media_uploaded_then_retrievable():
    # upload via the s3 backend, then GET /media/{key} returns the bytes
    ...
async def test_s3_backend_rejects_non_image_415_and_oversized_413():
    ...
async def test_media_key_cannot_escape_bucket_prefix():
    ...
async def test_unknown_media_backend_rejected():
    ...
```

- [ ] **Step 2: Run to verify they fail** — FAIL.
- [ ] **Step 3: Implement** the interface, both stores, the factory, settings (with validation), wiring, and the serve-by-streaming path for s3. Keep validation above the store. Add MinIO to compose. Use `fakeredis`/`moto`/real MinIO as appropriate for tests, chosen for fidelity.
- [ ] **Step 4: Run to verify they pass**, then the full suite (local backend keeps every existing posts test green).
- [ ] **Step 5: Commit** — `git commit -m "store media in shared object storage with a pluggable backend"`

---

## Task 4: Verify the fix at scale, document the stage

**Files:**
- Modify: `docs/stages/stage-03-findings.md` (the "after" section), `README.md`, `ops/nginx.conf` (health checks)
- Create: `docs/stages/stage-03-horizontal.md`

**Interfaces:** none (measurement + documentation + LB hardening).

- [ ] **Step 1: Add load-balancer health checks** to `ops/nginx.conf` (and compose healthchecks for redis/minio) so a dead instance is taken out of rotation.
- [ ] **Step 2: Run the fixed horizontal topology** (nginx + N instances + redis + minio, backends set to redis/s3). Confirm the break is gone: a logged-in user stays logged in across instances, and uploaded images load from any instance. Run the Locust scenario and capture throughput vs the stage-02 single-box ceiling (best-effort + documented).
- [ ] **Step 3: Write the "after" section** of `docs/stages/stage-03-findings.md` with the fixed behavior and the scaling numbers (labeled illustrative).
- [ ] **Step 4: Write `docs/stages/stage-03-horizontal.md`** — what horizontal scaling did, why sticky sessions are an anti-pattern (and what they would have cost), the new shared dependencies and single points of failure introduced (load balancer, Redis, object store) and how redundancy addresses them, and the decision rules.
- [ ] **Step 5: Extend `README.md`** stage map with stage 03.
- [ ] **Step 6: Confirm the full suite is green**, then commit — `git commit -m "stage-03 horizontal scaling findings and docs"`

---

## Self-Review

**1. Spec coverage.** Module 3 topics map to tasks: multiple instances behind a load balancer (Task 1), the break of logout and missing images (Task 1), statelessness and where sessions live (Task 2), shared object storage for media (Task 3), load-balancer behavior and sticky-session anti-pattern (Task 4), new dependencies and single points of failure plus redundancy (Task 4).

**2. Step scan.** Code steps name files, settings, and the interface methods; the demonstration and measurement steps are explicitly best-effort and documented. Test steps name the behavior asserted.

**3. Type consistency.** `SessionStore` (create/get/delete) and `MediaStore` (save/serve) are defined once and consumed by routers and `main.py`. `session_backend`/`media_backend` setting names are consistent across config, compose, and docs.

**4. Review Focus.** Cross-instance session visibility (Task 2 test), cross-instance media retrieval (Task 3 test), the real break with default backends (Tasks 1 and 4), validation parity and traversal safety on s3 (Task 3 tests), and unknown-backend rejection (Tasks 2 and 3 tests) are each pinned to a task.

**5. Proportion.** This is a meaty stage (load balancer plus two state externalizations), so it is four real tasks. The plan gives interfaces and test intents, not implementations.
