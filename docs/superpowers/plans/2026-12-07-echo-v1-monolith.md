# Echo v1 Monolith + Harness Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the `stage-01-monolith` baseline of Echo — a small but complete FastAPI social-feed app running as a single process against Postgres — plus the local Docker Compose harness (observability + Locust) that drives it until it visibly breaks.

**Architecture:** One FastAPI process, one Postgres database, sessions held in-process, media written to local disk. These last two are deliberate: they are the assumptions Module 3 later exposes when a second instance appears. The app is instrumented for Prometheus/Grafana and driven by a Locust scenario so the first load test shows real p99 and error-rate numbers. Everything runs on a laptop via `docker compose`; nothing touches a cloud.

**Tech Stack:** Python 3.12 · FastAPI · SQLAlchemy 2.0 (async) + asyncpg · Alembic · Pydantic v2 · Argon2 (password hashing) · pytest + pytest-asyncio + httpx · `prometheus-fastapi-instrumentator` · Prometheus + Grafana + Locust · uv (packaging) · Docker Compose.

**Spec:** `docs/2026-12-07-practical-system-design-course-design.md` (course design; this plan builds the A-track foundation referenced in §6–§8).

## Global Constraints

- **Python-first, FastAPI.** Idiomatic modern Python 3.12; async throughout.
- **Single process, single Postgres.** No horizontal scaling, no cache, no queue in this stage — those are later stages. Do not add them early.
- **Sessions in-process; media on local disk — on purpose.** Session state lives in an in-memory store keyed by an opaque cookie; uploaded files are written under a local `media/` directory. These are intentional stage-01 assumptions. Do not externalize them; Module 3 depends on them being here to break.
- **Local only.** All infrastructure runs via `docker compose`; no cloud services, no paid accounts.
- **One evolving repo, tagged per stage.** This plan ends on git tag `stage-01-monolith`.
- **Failure must be observable.** The app exposes `/metrics`; the compose stack brings up Prometheus + Grafana + Locust so a load test shows measured p99/error-rate, not asserted claims.
- **Package name:** the Python package is `echo`. Service name in compose is `app`.

## Review Focus

Inputs the spec implies but the happy-path tests would miss; each line's test is added to the owning task.

- **Duplicate signup** (username already taken) → `409`, not `500`. *(Task 3)*
- **Bad credentials** (unknown user or wrong password) → `401`, no session issued. *(Task 3)*
- **Missing/invalid session** on a protected route → `401`. *(Task 3)*
- **Empty feed** (user follows nobody) → `200` with `[]`, not an error. *(Task 5)*
- **Non-image or oversized upload** → `415`/`413`, not a crash or a saved junk file. *(Task 4)*
- **Double-like** the same post → idempotent; like count stays 1. *(Task 6)*
- **Claim a sold-out Drop** (capacity reached) → `409 sold out`; **double-claim by same user** → `409 already claimed`. The *concurrent* race is deliberately left unfixed and is demonstrated, not prevented, in Task 8. *(Task 7, Task 8)*

---

## File Structure

- `pyproject.toml`, `uv.lock` — packaging, pinned deps.
- `docker-compose.yml`, `Dockerfile`, `.env.example` — local stack (app, db, prometheus, grafana, locust).
- `ops/prometheus.yml`, `ops/grafana/` — scrape config + a provisioned dashboard (RPS, p50/p95/p99, error rate).
- `loadtests/locustfile.py` — the Locust scenario.
- `src/echo/main.py` — FastAPI app factory, router registration, instrumentation, `/healthz`.
- `src/echo/config.py` — settings (DB URL, media dir, limits) via Pydantic settings.
- `src/echo/db.py` — async engine, session factory, `get_session` dependency.
- `src/echo/models.py` — SQLAlchemy models: `User`, `Post`, `Follow`, `Like`, `Drop`, `DropClaim`.
- `src/echo/schemas.py` — Pydantic request/response models.
- `src/echo/sessions.py` — in-process session store + `current_user` dependency.
- `src/echo/security.py` — Argon2 hash/verify.
- `src/echo/routers/auth.py`, `posts.py`, `social.py`, `drops.py` — endpoints by responsibility.
- `src/echo/media.py` — local-disk upload save/serve + validation.
- `alembic/` — migration env + versions.
- `tests/conftest.py` — async test client + transactional DB fixture.
- `tests/test_*.py` — one file per router/concern.

---

## Task 1: Repo scaffold, app skeleton, test harness, compose(db)

**Files:**
- Create: `pyproject.toml`, `Dockerfile`, `docker-compose.yml`, `.env.example`, `.gitignore`
- Create: `src/echo/main.py`, `src/echo/config.py`, `src/echo/db.py`
- Test: `tests/conftest.py`, `tests/test_health.py`

**Interfaces:**
- Produces: `create_app() -> FastAPI` in `src/echo/main.py`; `get_settings() -> Settings` in `config.py` (fields: `database_url: str`, `media_dir: Path`, `max_upload_bytes: int = 5_000_000`); `get_session() -> AsyncIterator[AsyncSession]` in `db.py`. `GET /healthz` → `{"status": "ok"}`.
- `conftest.py` produces: `client` fixture (an `httpx.AsyncClient` bound to the app via ASGI transport) and `db_session` fixture (a rolled-back `AsyncSession` per test against a disposable Postgres schema).

- [ ] **Step 1: Write the failing test** — `tests/test_health.py`

```python
async def test_healthz_ok(client):
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
```

- [ ] **Step 2: Run it to verify it fails** — `uv run pytest tests/test_health.py -v` → FAIL (app/fixture undefined).
- [ ] **Step 3: Scaffold the project** — `pyproject.toml` (deps from Tech Stack), `src/echo/config.py` (`Settings`, `get_settings`), `src/echo/db.py` (async engine + `get_session`), `src/echo/main.py` (`create_app()` registering `/healthz`), and `tests/conftest.py` (`client` + `db_session` fixtures). Choose idiomatic structure; the only fixed contracts are the signatures above.
- [ ] **Step 4: Add `Dockerfile`, `docker-compose.yml` (services `app` + `db` only for now), `.env.example`** so `docker compose up` boots the app against Postgres.
- [ ] **Step 5: Run it to verify it passes** — `uv run pytest tests/test_health.py -v` → PASS.
- [ ] **Step 6: Verify the stack boots** — `docker compose up -d db app` then `curl localhost:8000/healthz` returns `{"status":"ok"}`.
- [ ] **Step 7: Commit** — `git add -A && git commit -m "chore: scaffold echo app, test harness, and local db stack"`

---

## Task 2: Data model + migrations

**Files:**
- Create: `src/echo/models.py`, `alembic/env.py`, `alembic/versions/0001_initial.py`
- Test: `tests/test_models.py`

**Interfaces:**
- Produces SQLAlchemy models (table/column names are a contract later tasks rely on):
  - `User(id: int pk, username: str unique, password_hash: str, created_at)`
  - `Post(id, author_id -> users.id, body: str, image_path: str | None, created_at)`
  - `Follow(follower_id, followee_id, created_at)` — composite PK `(follower_id, followee_id)`
  - `Like(user_id, post_id, created_at)` — composite PK `(user_id, post_id)` (uniqueness = idempotent likes)
  - `Drop(id, title, capacity: int, claimed_count: int default 0, created_at)`
  - `DropClaim(drop_id, user_id, created_at)` — composite PK `(drop_id, user_id)`

- [ ] **Step 1: Write the failing test** — `tests/test_models.py`

```python
async def test_like_is_unique_per_user_post(db_session):
    # inserting the same (user_id, post_id) twice raises IntegrityError
    ...
async def test_follow_composite_pk(db_session):
    ...
```

- [ ] **Step 2: Run to verify it fails** — `uv run pytest tests/test_models.py -v` → FAIL (models undefined).
- [ ] **Step 3: Define the models** in `src/echo/models.py` exactly per the Interfaces block (SQLAlchemy 2.0 `Mapped`/`mapped_column`).
- [ ] **Step 4: Wire Alembic** (`alembic/env.py` targeting the models' metadata) and generate `0001_initial`. Confirm `alembic upgrade head` creates all tables.
- [ ] **Step 5: Run to verify it passes** — `uv run pytest tests/test_models.py -v` → PASS.
- [ ] **Step 6: Commit** — `git commit -am "feat: add core data model and initial migration"`

---

## Task 3: Auth — signup, login, logout, in-process sessions

**Files:**
- Create: `src/echo/security.py`, `src/echo/sessions.py`, `src/echo/routers/auth.py`, `src/echo/schemas.py` (auth parts)
- Modify: `src/echo/main.py` (register auth router)
- Test: `tests/test_auth.py`

**Interfaces:**
- Consumes: `User` model (Task 2), `get_session` (Task 1).
- Produces:
  - `security.hash_password(pw: str) -> str`, `security.verify_password(pw: str, hashed: str) -> bool` (Argon2).
  - `sessions.SessionStore` — in-memory dict; `create(user_id: int) -> str` (returns opaque token), `get(token: str) -> int | None`, `delete(token: str) -> None`. **Deliberately in-process.**
  - `sessions.current_user(...) -> User` FastAPI dependency: reads the `echo_session` cookie, returns the `User` or raises `401`.
  - Endpoints: `POST /auth/signup {username,password}` → `201 {id,username}`; `POST /auth/login` → `200` + sets `echo_session` cookie; `POST /auth/logout` → `204`; `GET /me` → `200 {id,username}` (protected).

- [ ] **Step 1: Write the failing tests** — `tests/test_auth.py`, covering happy path **and** the Review-Focus cases:

```python
async def test_signup_then_login_sets_cookie(client): ...
async def test_duplicate_signup_returns_409(client): ...
async def test_login_bad_password_returns_401(client): ...
async def test_me_without_session_returns_401(client): ...
async def test_logout_clears_session(client): ...
```

- [ ] **Step 2: Run to verify they fail** — `uv run pytest tests/test_auth.py -v` → FAIL.
- [ ] **Step 3: Implement** `security.py`, `sessions.py`, and `routers/auth.py` per the Interfaces block; register the router in `main.py`. Map the unique-username violation to `409`, bad credentials to `401`.
- [ ] **Step 4: Run to verify they pass** — `uv run pytest tests/test_auth.py -v` → PASS.
- [ ] **Step 5: Commit** — `git commit -am "feat: auth with in-process sessions (stage-01 assumption)"`

---

## Task 4: Posts + local-disk media upload

**Files:**
- Create: `src/echo/media.py`, `src/echo/routers/posts.py`; Modify: `schemas.py`, `main.py`
- Test: `tests/test_posts.py`

**Interfaces:**
- Consumes: `current_user` (Task 3), `Post` model (Task 2), `Settings.media_dir`/`max_upload_bytes` (Task 1).
- Produces:
  - `media.save_upload(file: UploadFile) -> str` — validates content-type is an image and size ≤ limit, writes under `media_dir`, returns a relative `image_path`; raises `415` (bad type) / `413` (too large). **Deliberately local disk.**
  - Endpoints: `POST /posts` (multipart: `body` + optional `image`) → `201 {id, body, image_url}` (protected); `GET /posts/{id}` → `200`; `GET /media/{path}` serves a file from `media_dir`.

- [ ] **Step 1: Write the failing tests** — including Review-Focus upload cases:

```python
async def test_create_post_with_image(client, as_user): ...
async def test_create_post_text_only(client, as_user): ...
async def test_reject_non_image_upload_415(client, as_user): ...
async def test_reject_oversized_upload_413(client, as_user): ...
```

- [ ] **Step 2: Run to verify they fail** → FAIL.
- [ ] **Step 3: Implement** `media.py` and `routers/posts.py`; register router. Add an `as_user` fixture (signs up + logs in, returns an authed client) to `conftest.py` if not already present.
- [ ] **Step 4: Run to verify they pass** → PASS.
- [ ] **Step 5: Commit** — `git commit -am "feat: posts with local-disk media upload (stage-01 assumption)"`

---

## Task 5: Follows + feed

**Files:**
- Create: `src/echo/routers/social.py` (follow parts); Modify: `schemas.py`, `main.py`
- Test: `tests/test_feed.py`

**Interfaces:**
- Consumes: `current_user`, `Follow`, `Post`.
- Produces: `POST /users/{id}/follow` → `204`; `DELETE /users/{id}/follow` → `204`; `GET /feed?limit=&cursor=` → `200 [Post...]` = posts authored by people the current user follows, newest first (fan-out-on-read: a join/subquery at read time — this is the naive baseline later stages optimize).

- [ ] **Step 1: Write the failing tests** — including the empty-feed Review-Focus case:

```python
async def test_feed_shows_followed_authors_posts(client): ...
async def test_feed_excludes_unfollowed(client): ...
async def test_feed_empty_when_following_nobody_returns_200_empty(client): ...
```

- [ ] **Step 2: Run to verify they fail** → FAIL.
- [ ] **Step 3: Implement** follow endpoints and the read-time feed query in `routers/social.py`.
- [ ] **Step 4: Run to verify they pass** → PASS.
- [ ] **Step 5: Commit** — `git commit -am "feat: follows and read-time feed"`

---

## Task 6: Likes (idempotent)

**Files:**
- Modify: `src/echo/routers/social.py`, `schemas.py`
- Test: `tests/test_likes.py`

**Interfaces:**
- Consumes: `current_user`, `Like`, `Post`.
- Produces: `POST /posts/{id}/like` → `204`; `DELETE /posts/{id}/like` → `204`; like count surfaced on `GET /posts/{id}` as `like_count: int`. Liking twice is idempotent (relies on the `Like` composite PK from Task 2).

- [ ] **Step 1: Write the failing test** — Review-Focus double-like case:

```python
async def test_like_is_idempotent_count_stays_one(client): ...
async def test_unlike_decrements(client): ...
```

- [ ] **Step 2: Run to verify it fails** → FAIL.
- [ ] **Step 3: Implement** like/unlike with upsert-or-ignore semantics; expose `like_count`.
- [ ] **Step 4: Run to verify it passes** → PASS.
- [ ] **Step 5: Commit** — `git commit -am "feat: idempotent likes with counts"`

---

## Task 7: Drops (limited-capacity) — naive, deliberately racy

**Files:**
- Create: `src/echo/routers/drops.py`; Modify: `schemas.py`, `main.py`
- Test: `tests/test_drops.py`

**Interfaces:**
- Consumes: `current_user`, `Drop`, `DropClaim`.
- Produces: `POST /drops {title, capacity}` → `201 {id,...,claimed_count}`; `POST /drops/{id}/claim` → `201` on success, `409 sold out` when `claimed_count >= capacity`, `409 already claimed` for a repeat by the same user; `GET /drops/{id}` → `200`.
- **Implementation is intentionally the naive check-then-act:** read `claimed_count`, compare to `capacity`, then insert a claim and increment. Correct under no concurrency; it has a lost-update/oversell race under load — that race is the teaching payload of Module 4 and must NOT be guarded here. A code comment marks it: `# STAGE-01: naive check-then-act — raced on purpose; fixed in Module 4`.

- [ ] **Step 1: Write the failing tests** — single-threaded correctness only (the race is shown in Task 8, not asserted here):

```python
async def test_claim_succeeds_until_capacity(client):  # sequential claims fill it
    ...
async def test_claim_sold_out_returns_409(client): ...
async def test_double_claim_same_user_returns_409(client): ...
```

- [ ] **Step 2: Run to verify they fail** → FAIL.
- [ ] **Step 3: Implement** `routers/drops.py` as the naive check-then-act, with the STAGE-01 comment. Do not add locking or `SELECT ... FOR UPDATE`.
- [ ] **Step 4: Run to verify they pass** → PASS.
- [ ] **Step 5: Commit** — `git commit -am "feat: drops with naive check-then-act (race left for Module 4)"`

---

## Task 8: Observability + Locust harness + the first visible break

**Files:**
- Modify: `src/echo/main.py` (add `/metrics` via `prometheus-fastapi-instrumentator`), `docker-compose.yml` (add `prometheus`, `grafana`, `locust`)
- Create: `ops/prometheus.yml`, `ops/grafana/` (datasource + dashboard JSON), `loadtests/locustfile.py`
- Test: `tests/test_metrics.py`

**Interfaces:**
- Produces: `GET /metrics` (Prometheus exposition); a Grafana dashboard panel set for RPS, p50/p95/p99 latency, and error rate; a Locust `EchoUser` scenario that signs up, posts, reads the feed, and hammers `POST /drops/{id}/claim` on a low-capacity Drop.

- [ ] **Step 1: Write the failing test** — `tests/test_metrics.py`:

```python
async def test_metrics_endpoint_exposes_request_histogram(client):
    await client.get("/healthz")
    r = await client.get("/metrics")
    assert r.status_code == 200
    assert "http_request_duration_seconds" in r.text
```

- [ ] **Step 2: Run to verify it fails** → FAIL.
- [ ] **Step 3: Instrument the app** (`/metrics`) and bring up `prometheus`, `grafana`, `locust` in compose with `ops/` config and a provisioned dashboard.
- [ ] **Step 4: Run to verify it passes** — `uv run pytest tests/test_metrics.py -v` → PASS.
- [ ] **Step 5: Write `loadtests/locustfile.py`** — the `EchoUser` scenario described above.
- [ ] **Step 6: Capture the break (manual verification, not a unit test)** — `docker compose up -d`, start Locust against the app, ramp users until the single process saturates. Confirm on the Grafana dashboard that p99 climbs and error rate rises as load grows. Record the Locust/Grafana numbers in `docs/stages/stage-01-findings.md` (the raw material for the Module 1.5 lesson). This is the whole point of stage 01: the break is measured, not asserted.
- [ ] **Step 7: Commit** — `git commit -am "feat: observability stack + locust harness; capture first saturation break"`

---

## Task 9: Stage README + tag `stage-01-monolith`

**Files:**
- Create: `docs/stages/stage-01-monolith.md`, root `README.md`

**Interfaces:** none (documentation + tag).

- [ ] **Step 1: Write `docs/stages/stage-01-monolith.md`** — what the stage is, how to run it (`docker compose up`, run the load test), the deliberate assumptions (in-process sessions, local-disk media, naive Drops claim), and a "what breaks next" pointer to Modules 2–3.
- [ ] **Step 2: Write `README.md`** — one-paragraph project intro + quickstart + the stage map.
- [ ] **Step 3: Verify the whole suite is green** — `uv run pytest -q` → all pass.
- [ ] **Step 4: Commit and tag** — `git commit -am "docs: stage-01 readme and findings"` then `git tag stage-01-monolith`.

---

## Self-Review

**1. Spec coverage.** This plan implements the A-track foundation for §6 (Echo project: auth/sessions, media, read-heavy feed, async-ready, Drops), §8 (observability toolkit: Prometheus/Grafana/Locust, local Docker Compose), and the Module 0.9/1.x deliverable "running app + first load test." Later stages (M2 vertical, M3 horizontal, M4+ data tier) are explicitly out of scope and become follow-on plans — noted in Scope.

**2. Step scan.** Each code step names a file + signature from an Interfaces block; bodies are omitted (the naive-Drops algorithm is pinned by a comment + tests, not a code block). No "handle edge cases" filler. Task 8 Step 6 is a manual verification by design (the break is measured, not unit-tested) and says so.

**3. Type consistency.** Model/table names (`User`, `Post`, `Follow`, `Like`, `Drop`, `DropClaim`) are defined in Task 2 and reused verbatim in Tasks 3–7. `current_user`, `get_session`, `save_upload`, `SessionStore` keep one signature across references.

**4. Review Focus.** All seven listed failure modes have a named test in their owning task (duplicate signup / bad creds / no-session → Task 3; empty feed → Task 5; bad/oversized upload → Task 4; double-like → Task 6; sold-out/double-claim → Task 7). The concurrent Drops race is intentionally demonstrated (Task 8), not prevented — flagged so a reviewer doesn't "fix" it.

**5. Proportion.** The plan is interfaces + test names, not implementations; it is shorter than the app it specifies. The one embedded algorithm note (naive check-then-act) exists because the spec requires that exact non-obvious shape.
