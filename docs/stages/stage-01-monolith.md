# Stage 01: the monolith

This is Echo v1 — a single FastAPI process, one Postgres database, no
caches, no load balancer, no queues. It is the starting point for the
whole course: a small social-feed app with auth, posts with image
uploads, follows, a feed, likes, and a limited-capacity "Drops" feature,
all running in one process so we have something real to break.

## What's here

- Sign up / log in with a session cookie (`POST /auth/signup`, `POST /auth/login`).
- Post short text + an image (`POST /posts`), stored on local disk.
- Follow other users and read a feed (`GET /feed`) assembled from who you follow.
- Like posts, idempotently (`POST /posts/{id}/like`).
- Drops: a limited-capacity claim (`POST /drops/{id}/claim`), a seat-at-a-time giveaway.
- `/healthz` and `/metrics` (Prometheus format) on the app itself.

## Running it

Bring up the full stack with Docker Compose:

```
docker compose up -d
```

This starts five containers:

| service    | what it is                          | host port |
|------------|--------------------------------------|-----------|
| `db`       | Postgres 16                          | 5442      |
| `app`      | the Echo FastAPI app (uvicorn)       | 8000      |
| `prometheus` | scrapes `app:8000/metrics` every 5s | 9090      |
| `grafana`  | dashboard "Echo: requests + saturation" | 3002   |
| `locust`   | the load-test harness                | 8089      |

Grafana is at `http://localhost:3002` (admin/admin, or just open it —
anonymous Admin access is enabled for local use) and the dashboard is
already provisioned. Prometheus's own UI is at `http://localhost:9090`
if you want to query metrics directly. Locust's web UI is at
`http://localhost:8089`, or run it headless:

```
docker compose exec locust locust -f /mnt/locust/locustfile.py \
  --host http://app:8000 --headless -u 1000 -r 200 -t 90s
```

The Locust scenario (`loadtests/locustfile.py`) signs up a user, logs
in, then mixes `POST /posts`, `GET /feed`, and `POST /drops/{id}/claim`
against a Drop created ahead of time.

For local (non-Docker) development, tests, or running the app directly
against the Dockerized Postgres, copy `.env.example` to `.env` — it
already points `DATABASE_URL` at `localhost:5442`, the host port the
`db` service publishes.

## Deliberate stage-01 assumptions

These are not bugs. They're the simplest thing that works for one
process, and each one is a known, named corner that a later stage
replaces on purpose:

- **Sessions live in memory.** `SessionStore` (`src/echo/sessions.py`) is a
  plain dict on `app.state`, mapping a token to a user id. Fine for one
  process; it means two app instances behind a load balancer would not
  share logins, which Module 3 (horizontal scaling) fixes.
- **Media is local disk.** `save_upload` (`src/echo/media.py`) validates
  and writes uploads straight into `settings.media_dir` on the app
  container's own filesystem. Fine for one process; a second instance
  would not see another instance's uploads, which Module 3 also fixes
  by moving storage somewhere every server can reach.
- **Drops claiming is a naive check-then-act.** `claim_drop`
  (`src/echo/routers/drops.py`) reads `claimed_count`, compares it to
  `capacity`, then inserts a claim and increments the counter, with no
  locking in between. Correct for one claimant at a time; under
  concurrent claims it has a lost-update race that can oversell the
  Drop. This is left in on purpose — it's the teaching payload for the
  later module on races and locking (Module 4d), not something to fix
  here.

## What breaks next

Stage 01 was load-tested with Locust while Prometheus scraped the app
and Grafana charted it. The measured results — including the exact
point where a single process stops coping — are written up in
[`stage-01-findings.md`](./stage-01-findings.md): the short version is
that the first real wall is the SQLAlchemy connection pool filling up
under concurrent load, not CPU or memory, and that Argon2 password
hashing on the single event loop makes auth the worst-hit endpoint
before everything else.

That's the launch point for the next stages: Module 2 (vertical
scaling) gives the process more room and moves the database onto its
own machine, which buys time but not a way out of the single point of
failure. Module 3 (horizontal scaling) runs several copies of Echo
behind a load balancer — which is exactly where the two assumptions
above (in-process sessions, local-disk media) stop working and have to
be replaced for real. The naive Drops claim stays racy until Module 4d
covers locking and transactions directly.
