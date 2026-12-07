# Stage 01 findings: the first visible break

This is the raw material for the Module 1.5 lesson: numbers from actually
running Locust against the single-process Echo monolith, with Prometheus
scraping `/metrics` and Grafana charting it, not a predicted or asserted
result.

## Setup

```
docker compose up -d
docker compose exec locust locust -f /mnt/locust/locustfile.py \
  --host http://app:8000 --headless -u <users> -r <spawn-rate> -t <duration>
```

- App: single `uvicorn` process, default 1 worker, inside the `app` container.
- DB: Postgres 16, single instance, SQLAlchemy async engine with its
  default pool (`pool_size=5`, `max_overflow=10` -> 15 connections max).
- Prometheus scrapes `app:8000/metrics` every 5s (`ops/prometheus.yml`).
- Grafana dashboard `Echo: requests + saturation` (`ops/grafana/dashboards/echo.json`),
  provisioned automatically, at `http://localhost:3002` (admin/admin, or
  anonymous Admin access is enabled for local use).
- Locust scenario: `loadtests/locustfile.py` -- `EchoUser` signs up, logs
  in, then mixes `POST /posts`, `GET /feed`, and `POST /drops/{id}/claim`
  against one Drop created with `capacity=20` before the run starts.

Three runs were made, ramping load each time, to find where the single
process stops coping.

## Run 1: 50 users, spawn rate 20, 30s -- baseline, no stress

```
Aggregated   2624 reqs   0 failures (0.00%)   avg 33ms   max 1467ms   RPS 87.9
p50=2ms  p90=4ms  p95=200ms  p98=630ms  p99=790ms
```

No errors, no visible degradation. The claim endpoint (`/drops/24/claim`,
1416 requests) and the feed both answer in low single-digit milliseconds
at the median. This is the single process comfortably inside its
capacity.

## Run 2: 300 users, spawn rate 50, 60s -- tail latency starts to bend

```
Aggregated   24858 reqs   0 failures (0.00%)   RPS ~415-863 (bursty during ramp)
p50=3ms  p90=15ms  p95=260ms  p98=2800ms  p99=5800ms  max=15306ms
```

Still zero request failures (no 5xx), but the tail percentiles are no
longer flat: p99 jumped from ~0.8s to ~5.8s, and `/auth/signup` /
`/auth/login` -- which both do Argon2 password hashing, CPU-bound work on
the single event loop -- show the worst average latencies (up to 4.1s
average, 15.3s max for signup). This is the process queuing work, not
failing it yet.

## Run 3: 1000 users, spawn rate 200, 90s -- the break

```
Aggregated   38459 reqs   2904 failures (7.55%)   RPS peaked ~935 (Prometheus, 30s rate window)
p50=120ms  p90=2600ms  p95=8800ms  p98=26000ms  p99=30000ms  max=50988ms
```

Per-endpoint breakdown (Locust console):

| endpoint              | reqs  | failures      | p99     | max    |
|------------------------|-------|---------------|---------|--------|
| `POST /auth/login`    | 1000  | 84 (8.4%)     | 30000ms | 30761ms|
| `POST /auth/signup`   | 1000  | 0 (0.0%)*     | 45000ms | 50988ms|
| `POST /drops/26/claim`| 20287 | 96 (0.5%)     | 20000ms | 31103ms|
| `GET /feed`           | 10116 | 1723 (17.0%)  | 23000ms | 30801ms|
| `POST /posts`         | 6056  | 1001 (16.5%)  | 23000ms | 30481ms|

\* signup never 5xx'd, but routinely took 20-50 seconds under this load --
slow, not broken.

Error breakdown from the Locust run (`Error report`):

```
56   GET  /feed              -> 500 Internal Server Error
96   POST /drops/26/claim    -> 500 Internal Server Error
84   POST /auth/login        -> 500 Internal Server Error
34   POST /posts             -> 500 Internal Server Error
23   GET  /feed              -> ConnectionResetError
12   POST /posts             -> ConnectionResetError
955  POST /posts             -> 401 Unauthorized (cascading from failed login, see below)
1644 GET  /feed               -> 401 Unauthorized (cascading from failed login, see below)
```

**Root cause of the 500s**, straight from the app container's own logs:

```
sqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 10 reached,
connection timed out, timeout 30.00
```

The single process's async SQLAlchemy engine has the SQLAlchemy default
pool (5 base + 10 overflow = 15 connections). At 1000 concurrent users all
hitting the DB-backed endpoints (`/feed`, `/posts`, `/drops/{id}/claim`,
`/auth/login`), the pool fills, further requests queue for a connection
for up to the 30s pool timeout, and once that timeout elapses FastAPI
surfaces it as an unhandled `500`. This is the first real capacity wall
in the monolith -- not CPU, not the network, the DB connection pool.

**Root cause of the 401 cascade**: `EchoUser.on_start` does not check the
`POST /auth/login` response before moving on to tasks. When login itself
started timing out or 500'ing under load (84 of 1000 logins failed), the
affected simulated users ran their tasks without a valid session cookie,
producing a wave of `401`s on `/feed` and `/posts` that is a downstream
symptom of the login failures above, not an independent bug in those
endpoints.

**The process did not crash.** After the 1000-user run ended, `GET
/healthz` immediately returned `200` again -- the monolith degrades
(queues, times out, 500s) under this load, it does not die. That is itself
a useful, specific finding: the first wall here is Postgres connection
pool exhaustion inside a single app process, well before any OS-level
resource (CPU/FDs/memory) became the bottleneck in this environment.

## Prometheus numbers behind the above (same data Grafana renders)

Queried directly against Prometheus (`:9090`) during/after the run 3
window:

- `sum(http_requests_total) by (status)`, cumulative since container
  start: `2xx: 44932`, `4xx: 56667`, `5xx: 270` (the 270 lines up closely
  with the 56+96+84+34=270 Locust-reported 500s above).
- `sum(rate(http_requests_total[30s]))` (RPS) over the run-3 window
  peaked at **935.6 req/s** and **823.9 req/s** in adjacent 15s samples,
  up from a near-zero baseline moments before the ramp.
- `histogram_quantile(0.99, ...http_request_duration_seconds_bucket...)`
  saturates at `1.0` during the heavy window -- an artifact of the
  instrumentator's low-res bucket set for this metric (`0.1, 0.5, 1, +Inf`),
  which is enough to prove "more than 1% of requests took over a second"
  but not how much over. Switching to the unlabeled, high-resolution
  `http_request_duration_highr_seconds` histogram (buckets up to 60s)
  shows the real tail: p99 climbed from a ~10ms baseline to **57.1s** and
  **48.9s** in consecutive 15s samples at the peak of run 3, decaying back
  down to sub-second once the run ended.
- Error rate `sum(rate(http_requests_total{status="5xx"}[30s])) /
  sum(rate(http_requests_total[30s]))` rose to **6.3%** in a 30s window
  during the run, from 0% immediately before.

The Grafana dashboard's latency panel is built on
`http_request_duration_highr_seconds_bucket` for this reason (see its
panel description) rather than the default `http_request_duration_seconds_bucket`,
whose buckets top out at 1s before `+Inf`.

## Reproducing this

1. `docker compose up -d` (brings up `db`, `app`, `prometheus`, `grafana`,
   `locust`).
2. Open Grafana at `http://localhost:3002` (admin/admin or anonymous) --
   dashboard "Echo: requests + saturation" is already provisioned.
3. Either use the Locust web UI at `http://localhost:8089` (pick a user
   count/spawn rate/duration and click Start), or run headless:
   ```
   docker compose exec locust locust -f /mnt/locust/locustfile.py \
     --host http://app:8000 --headless -u 1000 -r 200 -t 90s
   ```
4. Watch the Grafana panels: RPS climbs with the ramp, the latency panel
   (p50/p95/p99) fans out as the pool fills, and the error-rate panel
   turns nonzero once `QueuePool` starts timing out requests.
5. Cross-check against `docker compose logs app` for the
   `sqlalchemy.exc.TimeoutError: QueuePool limit ...` lines -- that is the
   concrete, named capacity wall this stage hits first.

This environment's test ran on a single laptop with the `app`, `db`,
`prometheus`, `grafana`, and `locust` containers (plus unrelated
containers from other projects) all sharing the same Docker daemon, so
the exact numbers above (peak RPS, exact p99 in ms) are illustrative, not
a benchmark -- the mechanism (connection pool exhaustion -> 500s, auth
latency cascading into downstream 401s, process survives but degrades) is
the reproducible, load-independent part and is what later modules
(connection pooling, horizontal scaling, caching) exist to fix.
