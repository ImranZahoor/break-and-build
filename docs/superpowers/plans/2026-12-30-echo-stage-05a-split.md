# Echo Stage 05a (The split and the saga) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Extract a real, separately deployable Feed service (plus a FastAPI gateway) from the Echo monolith along the 4c outbox seam, with recipient resolution moved to a posts-core producer-side relay, and demonstrate the planted synchronous dual-write break and the outbox/queue saga fix, all under a `microservices` compose profile while the monolith and its 128 tests stay untouched and green.

**Architecture:** New code lives in a `services/` directory (feed-svc, its feed-worker, posts-core's producer relay, the gateway) and reuses `src/echo` domain modules by import without editing them. A new Redis stream carries per-recipient timeline-write events: posts-core still writes the 4c outbox row atomically with the post, a new producer-side relay resolves the author's followers and emits one `{user_id, post_id}` event per follower, the feed-worker applies each via the existing idempotent `add_to_timeline`, and feed-svc serves `GET /feed` by reading the timeline then hydrating post bodies through a synchronous bulk call to a new posts-core internal endpoint. The gateway validates the session cookie against shared Redis sessions and forwards a trusted `X-User-Id`.

**Tech Stack:** Python 3.12 (uv), FastAPI, SQLAlchemy async + asyncpg, Redis (redis.asyncio), httpx (inter-service + ASGITransport tests), Docker Compose. No new broker.

**Spec:** `docs/superpowers/specs/2026-12-30-echo-module-05-microservices-design.md` (Module 5, topics 5.1 and 5.2)

## Global Constraints

- The monolith stays the default and byte-for-byte intact: `src/echo/worker.py` (`relay_outbox`, `process_fanout_job`, `run_worker`), `src/echo/queue.py`'s `FANOUT_STREAM`/`FANOUT_GROUP`, and `src/echo/routers/social.py`'s `get_feed` are NOT modified. All 128 existing tests pass unmodified. `docker compose up` runs the monolith.
- New service code lives under `services/` and reuses `src/echo` by import. Additive changes to `src/echo` are allowed ONLY if they do not change existing behavior or break existing tests (the new internal hydrate endpoint is such an addition); do not refactor existing functions that tests depend on.
- Recipient resolution happens at the producer (posts-core relay), not the consumer. feed-svc and the feed-worker never import `Follow`, never open a Postgres session. feed-svc uses Redis + httpx only.
- The event contract for the split is a NEW stream `timeline:writes` carrying `{"user_id": int, "post_id": int}`, distinct from 4c's `FANOUT_STREAM` (`{post_id, author_id}`). 4c's stream and consumer are left alone.
- The `microservices` compose profile sets `SESSION_BACKEND=redis` so a cookie minted by posts-core is visible to the gateway and feed-svc.
- The planted synchronous dual-write (5.2's break) is a teaching artifact demonstrated in the findings via a throwaway script/transcript, NOT a committed product code path. The shipped product is the correct outbox saga only.
- COMMIT STYLE + DOC PROSE: short lowercase subjects; NO Co-Authored-By; NO Claude attribution; no em-dashes/en-dashes/scare quotes/fluff.
- Ends on tag `stage-05a-split` (controller creates after final review).

## Review Focus

- **Auth across the hop:** feed-svc must identify the requester only from the gateway's trusted `X-User-Id` header; a request to feed-svc without that header (or straight to feed-svc bypassing the gateway) must not serve someone else's feed. Pinned in Task 2 and Task 4.
- **Producer resolves current followers:** the relay must fan a post to exactly the author's current followers at relay time, one timeline-write event each, and mark the outbox row sent exactly as 4c does (publish-then-mark, at-least-once). Pinned in Task 3.
- **Idempotent apply across redelivery:** the feed-worker applying the same timeline-write event twice leaves the timeline unchanged (reuses `add_to_timeline`'s no-op ZADD). Pinned in Task 3.
- **Hydrate preserves timeline order:** feed-svc returns posts in timeline order (newest-first by post id), not in whatever order the bulk hydrate endpoint returns them. Pinned in Task 2.
- **Monolith untouched:** the 4c stream/worker/feed path and all 128 tests still work; the split is purely additive. Pinned in Task 5's full-suite run.

---

## Task 1: posts-core internal bulk hydrate endpoint

**Files:**
- Create: `src/echo/routers/internal.py` (a new additive router)
- Modify: `src/echo/main.py` (include the new router)
- Test: `tests/test_internal_hydrate.py`

**Interfaces:**
- Consumes: `Post` from `echo.models`, `get_session` from `echo.db`, the existing `FeedPost` schema from `echo.schemas` (the feed item shape: `id`, `author_id`, `body`, `image_url`).
- Produces: `POST /internal/posts:batch` taking `{"ids": [int]}` and returning `list[FeedPost]` (the posts whose ids are in the list, any order; missing ids simply absent). This is what feed-svc calls to hydrate a timeline.

- [ ] **Step 1: Write the failing test** in `tests/test_internal_hydrate.py` using the existing `client`/`as_user` fixtures: create two posts, `POST /internal/posts:batch` with both ids plus one nonexistent id, assert the response is the two real posts (match on `id`/`body`), and that a request with `{"ids": []}` returns `[]`.
- [ ] **Step 2: Run it, confirm it fails** -- `uv run pytest tests/test_internal_hydrate.py -v` (404/route missing).
- [ ] **Step 3: Implement the router:** `internal.py` defines `router = APIRouter()` and `async def batch_posts(body: PostBatchRequest, db = Depends(get_session)) -> list[FeedPost]` doing `select(Post).where(Post.id.in_(body.ids))` and mapping to `FeedPost`. Define `PostBatchRequest(BaseModel)` with `ids: list[int]` in `echo.schemas` (additive). Register in `main.create_app` with `app.include_router(internal.router)`. No auth dependency (internal, called service-to-service; a real system would network-isolate it; note this in a comment).
- [ ] **Step 4: Run it, confirm it passes**, then run the FULL suite `uv run pytest -q` and confirm the pre-existing count plus the new test (129 expected).
- [ ] **Step 5: Commit** -- `git commit -m "add internal bulk post hydrate endpoint"`

---

## Task 2: feed-svc read path (GET /feed)

**Files:**
- Create: `services/__init__.py`, `services/feed_svc/__init__.py`, `services/feed_svc/app.py`, `services/feed_svc/config.py`
- Test: `tests/services/test_feed_svc_read.py`

**Interfaces:**
- Consumes: `read_timeline` from `echo.timeline`; a Redis client (`redis.asyncio.Redis.from_url`); httpx for the hydrate call; `FeedPost` shape from the hydrate response; the internal endpoint from Task 1 (`POST /internal/posts:batch`).
- Produces: a FastAPI app `create_feed_app()` in `services/feed_svc/app.py` serving `GET /feed?limit=&cursor=` which reads `X-User-Id` from the request headers, reads that user's timeline from Redis, hydrates the post bodies via a bulk call to posts-core, and returns the posts in timeline order. `services/feed_svc/config.py` reads `REDIS_URL` and `POSTS_CORE_URL` from the environment.

- [ ] **Step 1: Write the failing test** in `tests/services/test_feed_svc_read.py`: seed a timeline for user 7 in a test Redis (fakeredis) with post ids [30, 20, 10] (newest first), stub the posts-core hydrate call (monkeypatch the feed-svc http client, or wire an ASGITransport to a tiny stub app) to return those three posts in a scrambled order, call `GET /feed` with header `X-User-Id: 7`, and assert the response is the three posts in timeline order [30, 20, 10]. A second test: `GET /feed` with no `X-User-Id` header returns 401.
- [ ] **Step 2: Run it, confirm it fails.**
- [ ] **Step 3: Implement `create_feed_app`:** `GET /feed` reads `X-User-Id` (401 if absent), `read_timeline(redis, user_id, limit, cursor)` to get ordered ids, POSTs `{"ids": ids}` to `f"{POSTS_CORE_URL}/internal/posts:batch"` via an httpx `AsyncClient`, then REORDERS the hydrated posts to match the timeline id order (build a dict by id, emit in `ids` order) and returns them. The Redis client and httpx client are app state built from `config.py`. For testability, allow the httpx client / base url to be injected (dependency or app.state) so the test can supply an ASGITransport stub.
- [ ] **Step 4: Run it, confirm both tests pass**, then full suite `uv run pytest -q` (still green; new tests added).
- [ ] **Step 5: Commit** -- `git commit -m "add feed service read path"`

---

## Task 3: producer-side relay and the feed-worker (the saga)

**Files:**
- Create: `services/posts_core/__init__.py`, `services/posts_core/relay.py`, `services/feed_svc/worker.py`
- Modify: `src/echo/queue.py` ONLY if a new stream/group constant is cleaner there; otherwise define `TIMELINE_WRITES_STREAM`/`TIMELINE_WRITES_GROUP` locally in `services/` (prefer local to keep `src/echo` untouched)
- Test: `tests/services/test_split_saga.py`

**Interfaces:**
- Consumes: `select`, `Follow`, `Outbox` from `echo.models`; `echo.db` session factory; `echo.queue.enqueue`/`ensure_group`/`read_group`/`ack`; `echo.timeline.add_to_timeline`. The outbox rows posts-core's existing `create_post` already writes (4c), payload `{post_id, author_id, created_at}`.
- Produces:
  - `services/posts_core/relay.py`: `async def relay_fanout(db, redis, batch_size=100) -> int` ------ select unsent `Outbox` rows (oldest first), for each resolve the author's current followers (`select(Follow.follower_id).where(Follow.followee_id == author_id)`), enqueue one `{"user_id": follower_id, "post_id": post_id}` event per follower to the `timeline:writes` stream, then mark the outbox row sent (publish-then-mark, same at-least-once discipline as 4c `relay_outbox`). Returns rows relayed. Plus a `run_relay()` loop entrypoint (`python -m services.posts_core.relay`).
  - `services/feed_svc/worker.py`: a consumer loop on the `timeline:writes` stream (`ensure_group` then `read_group`/`ack`) that for each event calls `add_to_timeline(redis, user_id, post_id, post_id, max_len)` and acks on success. Plus a `run_feed_worker()` entrypoint. `max_len` from env (`TIMELINE_MAX_LEN`, default 800, matching `settings.timeline_max_len`).

- [ ] **Step 1: Write the failing tests** in `tests/services/test_split_saga.py` (real Postgres via the existing `db_session`/`pg_schema` pattern for the Follow/Outbox rows, fakeredis for the stream+timeline):
  - `test_relay_fans_post_to_each_follower`: author A with followers F1, F2, F3; one unsent outbox row for a post by A; run `relay_fanout`; assert three events on the `timeline:writes` stream (one per follower) and the outbox row marked sent.
  - `test_feed_worker_applies_timeline_writes`: put two `{user_id, post_id}` events on the stream; run the worker once over them; assert each user's timeline contains the post id (via `read_timeline`).
  - `test_timeline_write_apply_is_idempotent`: apply the same event twice; the user's timeline still holds the post exactly once.
- [ ] **Step 2: Run them, confirm they fail.**
- [ ] **Step 3: Implement `relay_fanout` + `run_relay` and the feed-worker + `run_feed_worker`.** Define `TIMELINE_WRITES_STREAM = "timeline:writes"` and `TIMELINE_WRITES_GROUP = "feed-workers"` in `services/` (local constant module, e.g. `services/common.py`). The relay reuses the follower query that today lives in `process_fanout_job` (do not edit `process_fanout_job`; just write the same query here).
- [ ] **Step 4: Run them, confirm they pass**, then full suite `uv run pytest -q`.
- [ ] **Step 5: Commit** -- `git commit -m "add producer relay and feed worker for the split"`

---

## Task 4: the gateway

**Files:**
- Create: `services/gateway/__init__.py`, `services/gateway/app.py`, `services/gateway/config.py`
- Test: `tests/services/test_gateway.py`

**Interfaces:**
- Consumes: the shared session store (`make_session_store`/the store's lookup from `echo.sessions`) to validate the `echo_session` cookie; httpx to proxy; env `POSTS_CORE_URL`, `FEED_SVC_URL`, `REDIS_URL` (via `services/gateway/config.py`); the service registry is these two URLs (env-configured discovery).
- Produces: a FastAPI app `create_gateway_app()` that: validates the `echo_session` cookie against the shared session store and resolves the user id; routes `GET /feed` to `FEED_SVC_URL` and all other paths to `POSTS_CORE_URL`; forwards the original request (method, path, query, body, relevant headers) and ADDS `X-User-Id` for authenticated requests; returns the downstream response. Auth-optional paths (`/auth/signup`, `/auth/login`, `/healthz`) proxy to posts-core without requiring a session.

- [ ] **Step 1: Write the failing tests** in `tests/services/test_gateway.py`, wiring posts-core and feed-svc as ASGITransport stubs behind the gateway's httpx client:
  - `test_feed_routed_to_feed_svc_with_user_header`: a request with a valid session cookie to `GET /feed` reaches the feed-svc stub carrying `X-User-Id` equal to the session's user id.
  - `test_other_paths_routed_to_posts_core`: `GET /posts/1` with a valid cookie reaches the posts-core stub.
  - `test_feed_without_session_is_401`: `GET /feed` with no/invalid cookie returns 401 and never reaches feed-svc.
  - `test_login_proxies_without_session`: `POST /auth/login` reaches posts-core with no `X-User-Id` required.
- [ ] **Step 2: Run them, confirm they fail.**
- [ ] **Step 3: Implement `create_gateway_app`.** Session validation reuses `echo.sessions` against the shared Redis store; routing is a path check (`/feed` prefix vs everything else) selecting a base URL; proxying copies method/path/query/body and forwards the response status/headers/body. Inject the httpx client / session store via app.state so tests supply stubs.
- [ ] **Step 4: Run them, confirm they pass**, then full suite `uv run pytest -q`.
- [ ] **Step 5: Commit** -- `git commit -m "add gateway with session validation and routing"`

---

## Task 5: the microservices profile, the integration test, the demo, and stage docs

**Files:**
- Create: `docker-compose.microservices.yml` (the profile: posts-core, posts-core-relay, feed-svc, feed-worker, gateway, reusing the existing db and redis)
- Create: `services/feed_svc/Dockerfile` or reuse the repo image with different commands (prefer reusing the existing image + per-service `command`/entrypoints, no new Dockerfile unless needed)
- Create: `tests/services/test_split_integration.py`
- Create: `docs/stages/stage-05a-split.md` (lesson), `docs/stages/stage-05a-findings.md` (evidence)
- Modify: `README.md` (stage-05a paragraph), `docs/course/README.md` (mark Module 5 in progress / add 05a row)

**Interfaces:**
- Consumes: everything from Tasks 1-4; the existing `db`/`redis` compose services; `SESSION_BACKEND=redis`.

- [ ] **Step 1: Write the cross-service integration test** `tests/services/test_split_integration.py`: wire the gateway, posts-core (`create_app`), and feed-svc (`create_feed_app`) together via httpx ASGITransport in-process, sharing one fakeredis and one test Postgres schema. Drive the full flow: sign up + log in through the gateway (reaches posts-core), create a post as an author the logged-in user follows, run `relay_fanout` then the feed-worker once (the saga), then `GET /feed` through the gateway and assert the post appears, hydrated, in the user's feed. Assert the post write and the timeline write were NOT in one transaction (they are separate services/stores) by showing the feed is empty until the relay+worker run, then populated after.
- [ ] **Step 2: Run it, confirm it passes** (and the full suite `uv run pytest -q`).
- [ ] **Step 3: Author `docker-compose.microservices.yml`:** services `posts-core` (the app, `SESSION_BACKEND=redis`, no inline worker), `posts-core-relay` (`python -m services.posts_core.relay`), `feed-svc` (uvicorn `services.feed_svc.app:create_feed_app`), `feed-worker` (`python -m services.feed_svc.worker`), `gateway` (uvicorn `services.gateway.app:create_gateway_app`, the only published port), reusing `db` and `redis`. Set each service's env (`POSTS_CORE_URL`, `FEED_SVC_URL`, `REDIS_URL`, `DATABASE_URL` only where Postgres is needed: posts-core and posts-core-relay). Confirm `docker compose up` (no profile) still runs the monolith unchanged.
- [ ] **Step 4: Run the demos live** against the profile and capture real output for the findings: (a) the happy-path feed across services (post -> relay -> worker -> gateway GET /feed), (b) the planted dual-write break via a throwaway script that makes posts-core call feed-svc synchronously and loses the timeline write on a simulated feed-svc outage, then (c) the saga fix (the same outage, but the outbox retains the event and the relay delivers it once feed-svc returns). Label the throwaway clearly as a planted baseline.
- [ ] **Step 5: Write `stage-05a-findings.md`** (stage-04x findings shape: `## Setup`, numbered `## Part N` with real commands/output, `## Reading these together` table, `## Reproducing this` ending in cleanup) and `stage-05a-split.md` (lesson: the split and what it costs/buys; the dual-write break named as planted; the outbox saga across services; eventual consistency and idempotency; sagas/compensation named not built; `## Decision rules`; `## Known limits`). Update `README.md` and `docs/course/README.md`.
- [ ] **Step 6: Full suite** `uv run pytest -q`, confirm green, then **Commit** -- `git commit -m "stage-05a split findings docs and compose profile"`

---

## Self-review notes

- **Spec coverage:** 5.1 (the split) = Tasks 2-5 (feed-svc, gateway, profile, the happy-path across services); 5.2 (saga/outbox) = Task 3 (producer relay + idempotent feed-worker) and Task 5's break/fix demo. The producer-resolves-recipients decision = Task 3's `relay_fanout`. Auth across services = Task 4. Bulk hydrate = Task 1.
- **Type consistency:** `relay_fanout(db, redis, batch_size)`, `create_feed_app()`, `create_gateway_app()`, `POST /internal/posts:batch` + `PostBatchRequest{ids}`, `timeline:writes` stream + `{user_id, post_id}` event, `X-User-Id` header are named identically across tasks and the integration test.
- **Monolith preservation:** no task edits `worker.py`, `social.py`'s `get_feed`, `queue.py`'s `FANOUT_STREAM`, or any existing test; the only `src/echo` changes are the additive internal router + the `PostBatchRequest` schema, both exercised to confirm the suite stays green.
- **Review Focus coverage:** X-User-Id trust (Tasks 2/4), producer current-follower fan-out + publish-then-mark (Task 3), idempotent apply (Task 3), hydrate order (Task 2), monolith intact (Task 5). All pinned.
- **Proportion:** steps carry signatures, stream/event names, header names, and test assertions, not function bodies; the one place the exact behavior is pinned (publish-then-mark, reorder-to-timeline-order) is named in prose, not transcribed.
