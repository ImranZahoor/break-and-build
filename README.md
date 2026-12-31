# Echo

Echo is a small social-feed app. You sign up, post text and an image,
follow people, see a feed, like posts, and claim a limited-capacity
Drop. It is built from scratch and then evolved stage by stage under
deliberate load, as the running example for a practical system design
course. Each
stage is a working app that gets load-tested until something real
breaks, the break gets diagnosed with actual metrics, then fixed, with
the tradeoff named before moving on.

## Quickstart

Prerequisites: [uv](https://docs.astral.sh/uv/), Docker, and Docker
Compose.

Install dependencies:

```
uv sync
```

Bring up the full stack (app, Postgres primary and read replica,
Prometheus, Grafana, Locust):

```
docker compose up -d
```

The app is at `http://localhost:8000` (`/healthz`, `/metrics`),
Grafana at `http://localhost:3002`, Prometheus at
`http://localhost:9090`, and Locust at `http://localhost:8089`. The
Postgres primary is published on `localhost:5442` and its streaming
read replica on `localhost:5443` (same `echo`/`echo` credentials,
read-only; the app does not read from it yet). A Toxiproxy instance
sits in front of the primary for fault-injection demos: admin API on
`localhost:8474`, proxied Postgres listener on `localhost:5444`. The
app is not routed through it by default; see "Fault injection with
Toxiproxy" below.

### Fault injection with Toxiproxy

[Toxiproxy](https://github.com/Shopify/toxiproxy) is a TCP proxy that
injects faults (latency, timeouts, connection resets) between the app
and Postgres on demand, without touching app code. The `toxiproxy`
compose service proxies the primary (`db:5432`) under the name
`echo-db`, defined in `ops/toxiproxy/toxiproxy.json`, and starts with
no toxics, so traffic passes through unmodified until you add one.

To route the app through the proxy instead of straight to `db`, set
`DATABASE_URL` on the `app` service (compose) to
`postgresql+asyncpg://echo:echo@toxiproxy:5432/echo`, or
`postgresql+asyncpg://echo:echo@localhost:5444/echo` for a local
non-docker run. The default `DATABASE_URL` is unchanged and stays
direct to `db`.

Add and remove a latency toxic through the admin API
(`localhost:8474` from the host, `toxiproxy:8474` from another
compose service):

```
curl -s -X POST http://localhost:8474/proxies/echo-db/toxics \
  -d '{"name": "slow-query", "type": "latency", "attributes": {"latency": 1000}}'

curl -s -X DELETE http://localhost:8474/proxies/echo-db/toxics/slow-query
```

For running tests or the app outside Docker, copy `.env.example` to
`.env` (it already points at the Postgres port Docker Compose
publishes on the host) and run:

```
uv run pytest -q
```

## Stage map

- **Stage 01, monolith**: one FastAPI process, one Postgres
  instance, in-process sessions, local-disk media, a naive
  check-then-act Drops claim. See
  [`docs/stages/stage-01-monolith.md`](docs/stages/stage-01-monolith.md)
  for how to run it and what it deliberately assumes, and
  [`docs/stages/stage-01-findings.md`](docs/stages/stage-01-findings.md)
  for the measured numbers from the first load test and the first
  real capacity wall it hits.
- **Stage 02, vertical scaling**: a tunable connection pool,
  a bigger machine for the app and database, and more Postgres
  connection headroom. See
  [`docs/stages/stage-02-vertical.md`](docs/stages/stage-02-vertical.md)
  for what changed and the decision rule for when vertical scaling is
  worth it, and
  [`docs/stages/stage-02-findings.md`](docs/stages/stage-02-findings.md)
  for the measured comparison: the stage-01 wall pushed back by tuning,
  and the new wall (app CPU, not the database) that appears behind it.
- **Stage 03, horizontal scaling**: several copies of Echo
  behind an nginx load balancer, which immediately breaks the stage-01
  in-process session store and local-disk media (a logged-in user gets
  randomly logged out, uploaded images 404 about half the time) because
  that state is trapped in one process. The fix makes the app stateless:
  sessions move to Redis and media to a shared object store (MinIO),
  both pluggable via `SESSION_BACKEND` / `MEDIA_BACKEND`. See
  [`docs/stages/stage-03-horizontal.md`](docs/stages/stage-03-horizontal.md)
  for what horizontal scaling did, why sticky sessions are an
  anti-pattern, the new shared dependencies and how redundancy addresses
  them, and the decision rules, and
  [`docs/stages/stage-03-findings.md`](docs/stages/stage-03-findings.md)
  for the measured before (the break) and after (both breaks gone, and
  throughput scaling past the stage-02 single-box ceiling). Run it with
  the horizontal compose profile:
  ```
  docker compose -f docker-compose.yml -f docker-compose.horizontal.yml \
    up -d db redis minio app1 app2 nginx
  ```
  which serves the load-balanced app at `http://localhost:8088`.
- **Stage 04a, read replicas**: a streaming Postgres read
  replica (`db-replica`, host port 5443) alongside the primary, reads
  routed to the replica and writes always to the primary
  (`REPLICA_DATABASE_URL`, `src/echo/db.py`), plus a read-your-writes
  fix so a user's own fresh signup/login/post is never served stale by
  a lagging replica. Demonstrated against the real replica: a post that
  just committed on the primary is invisible to a different user's feed
  read for as long as the replica is behind, while the author's own
  immediate read of the same post is correct. See
  [`docs/stages/stage-04a-replicas.md`](docs/stages/stage-04a-replicas.md)
  for what a replica buys, the lag tradeoff, read-your-writes and its
  known limits (only signup/login/post set the marker; follow/like do
  not yet), and the decision rules, and
  [`docs/stages/stage-04a-findings.md`](docs/stages/stage-04a-findings.md)
  for the stale read shown before and after the fix, with exact
  commands and output. Run it with:
  ```
  docker compose up -d db db-replica app
  ```
- **Stage 04a.3, slow queries and pool exhaustion**: a slow
  query holds its connection for its whole duration, and enough
  concurrent slow queries occupy every connection the app's pool has,
  taking down requests that had nothing to do with the slow query along
  with it (including ones that should have been instant). Reproduced
  through the running app behind Toxiproxy and against a real table
  lock, fixed by bounding how long Postgres lets a query run
  (`DB_STATEMENT_TIMEOUT_MS`, `src/echo/config.py`/`src/echo/db.py`), so
  a stuck query gets cancelled and its connection goes back to the pool
  instead of staying checked out indefinitely. See
  [`docs/stages/stage-04a3-slow-query.md`](docs/stages/stage-04a3-slow-query.md)
  for why a slow query is a pool problem, the timeout's tradeoff (a
  cancelled query is an error for that request), and the decision
  rules, and
  [`docs/stages/stage-04a3-findings.md`](docs/stages/stage-04a3-findings.md)
  for the pool exhausted before and bounded after, with exact commands
  and output. See "Fault injection with Toxiproxy" above for how to
  route the app through the proxy for this demo.
- **Stage 04b, caching**: a Redis-backed cache-aside
  read-through layer in front of `GET /posts/{id}` (`CACHE_ENABLED`,
  `src/echo/cache.py`), off by default. Single-flight bounds a stampede
  on a hot key to one database call per key regardless of how many
  concurrent requests miss at once; negative caching bounds repeated
  requests for a key that doesn't exist the same way; TTL jitter spreads
  a batch of entries' expiries so they don't all miss together. Likes
  invalidate the cached post explicitly so a count change is visible on
  the next read, not after a TTL. See
  [`docs/stages/stage-04b-caching.md`](docs/stages/stage-04b-caching.md)
  for cache-aside versus write-through/write-behind, the three failure
  modes and their mitigations, the hot-key (celebrity) problem named and
  why caching alone doesn't solve it, and the decision rules, and
  [`docs/stages/stage-04b-findings.md`](docs/stages/stage-04b-findings.md)
  for the measured miss-then-hit, the stampede bounded to one database
  call, and negative caching, with exact commands and output. The base
  compose file has no Redis service; turn caching on by pointing
  `CACHE_ENABLED=true` and `REDIS_URL` at any reachable Redis (the
  horizontal profile's `redis` service, or a standalone container) --
  see `docs/stages/stage-04b-findings.md`'s "Setup" for the exact,
  reproducible local setup used for its demo.
- **Stage 04c, queues**: a Redis Streams queue and worker
  (`FANOUT_ENABLED`, `src/echo/queue.py`, `src/echo/timeline.py`,
  `src/echo/worker.py`) that moves fan-out off the request path: `POST
  /posts` writes a fanout event to a transactional outbox in the same
  transaction as the post instead of enqueueing directly, a relay
  publishes unsent outbox rows, and the worker fans each post out to
  every current follower's precomputed timeline, which `GET /feed`
  reads instead of running the stage-01 join. The consumer is
  idempotent and at-least-once (ack-after-success plus `XAUTOCLAIM`
  reclaim of abandoned jobs), and a message that fails
  `fanout_max_attempts` times is moved to a dead-letter stream instead
  of blocking every later message behind it. See
  [`docs/stages/stage-04c-queues.md`](docs/stages/stage-04c-queues.md)
  for fan-out-on-write versus fan-out-on-read and the celebrity
  problem, at-least-once delivery and why idempotency (not exact
  ordering) is the achievable guarantee, the dead-letter queue and
  head-of-line blocking, the dual-write problem and the transactional
  outbox, the decision rules, and the known limits, and
  [`docs/stages/stage-04c-findings.md`](docs/stages/stage-04c-findings.md)
  for a post reaching a follower's precomputed timeline through a real
  worker, a redelivered message not duplicating that timeline entry, a
  poison message landing on the dead-letter stream while a good message
  behind it still gets processed, and a post and its outbox event
  committing together then being relayed once, with exact commands and
  output. Off by default; turn it on with `FANOUT_ENABLED=true` and a
  reachable `REDIS_URL`, the same way stage 04b's cache is turned on --
  see `docs/stages/stage-04c-findings.md`'s "Setup" for the exact local
  run used for its demo, and `docker-compose.yml`'s `worker` service
  (behind the `fanout` profile, run alongside
  `docker-compose.horizontal.yml` for its `redis` service) for the
  dockerized path.
- **Stage 04d, concurrency control**: the stage-01 Drops claim's
  check-then-act race, finally fixed, and used as the live example for the
  concurrency-control toolkit. `Settings.drop_claim_strategy`
  (`naive`/`row_lock`/`atomic`) selects the claim implementation
  (`src/echo/drops_service.py`); `naive` -- the original raced
  check-then-act -- stays the default so the oversell break stays
  reproducible for teaching and every pre-04d test is unchanged. `row_lock`
  takes a `SELECT ... FOR UPDATE` on the drop row before checking capacity;
  `atomic` skips the lock and lets a single conditional `UPDATE` do the
  capacity check and increment atomically in the database. `lock_drops`
  locks multiple drops in a consistent ascending-id order, which is what
  keeps two transactions locking the same two rows from deadlocking (see
  `tests/test_drop_deadlock.py`). A standalone Redis distributed lock with
  a monotonic fencing token (`src/echo/locking.py`,
  `drop_lock_enabled`, default off) demonstrates distributed locking and
  the zombie-write problem in isolation; it is deliberately not wired into
  the claim path, since a single transactional database is the right tool
  for this particular invariant. See
  [`docs/stages/stage-04d-concurrency.md`](docs/stages/stage-04d-concurrency.md)
  for the check-then-act/lost-update/TOCTOU race, the three fixes
  (optimistic conditional update, pessimistic row lock, and the unique-key
  method already live in `DropClaim`'s composite primary key) and why no
  `CHECK` constraint is added by default, deadlocks/livelocks and
  consistent lock ordering, distributed locks and fencing tokens with the
  honest single-node-Redis caveat, the decision rules, and the known
  limits, and
  [`docs/stages/stage-04d-findings.md`](docs/stages/stage-04d-findings.md)
  for the naive strategy overselling a 5-capacity drop to 30 concurrent
  claimants, the atomic and row_lock strategies both bounding the same
  load to exactly 5 successful claims, a real Postgres deadlock (SQLSTATE
  `40P01`) reproduced and then avoided by ordered locking, and a fencing
  token rejecting a zombie write against a real disposable Redis, with
  exact commands and output. Off by default; flip
  `DROP_CLAIM_STRATEGY=atomic` (or `row_lock`) as an environment variable
  on a local run the same way earlier stages' flags are set -- see
  `docs/stages/stage-04d-findings.md`'s "Setup" for the exact local run
  used for its demo.
- **Stage 04e, sharding**: Postgres split into three
  independent shards (`ShardRouter`, `src/echo/sharding.py`), routed by
  consistent hashing on a user id. `shard_database_urls` (empty by
  default, unsharded) selects the DSNs; non-empty, `POST /posts` writes
  to the author's own shard and `GET /posts/{id}` scatters across every
  shard since a bare post id carries no shard information. The stage-01
  feed join can't span shards at all (`Follow` rows live on the
  follower's shard, `Post` rows on the author's), so `GET /feed` falls
  back to a scatter-gather merge (`_scatter_gather_feed`, `social.py`)
  when sharded and fan-out is off; stage 4c's fan-out-on-write is named
  as the actual production answer, since it pays the cross-shard fan-out
  once at write time instead of once per read. `keys_moved_fraction`/
  `modulo_moved_fraction` demonstrate consistent hashing's bounded
  resharding cost (roughly `1/(N+1)` of keys move when a shard is added)
  against modulo's near-total reshuffle. See
  [`docs/stages/stage-04e-sharding.md`](docs/stages/stage-04e-sharding.md)
  for shard-key selection and what a bad one costs, the feed join
  breaking and its two resolutions, data skew/hot shards (tied to the
  04b hot-key problem), resharding and virtual nodes, the decision
  rules, and the known limits (no cross-shard transactions or foreign
  keys, ambiguous bare post ids, per-shard replication out of scope, hash
  versus range partitioning), and
  [`docs/stages/stage-04e-findings.md`](docs/stages/stage-04e-findings.md)
  for posts landing on exactly the predicted shard, the real follow
  endpoint's write missing the sharded feed read (and the scatter-gather
  fix once follows are seeded on the right shard), one shard's row count
  dwarfing the others under a skewed posting pattern, and the measured
  resharding movement fractions, with exact commands and output. Off by
  default; run it with:
  ```
  docker compose up -d db db-shard-0 db-shard-1 db-shard-2
  ```
  and `SHARD_DATABASE_URLS` set to the three shard DSNs on a local run --
  see `docs/stages/stage-04e-findings.md`'s "Setup" for the exact local
  run used for its demo.
- **Stage 05a, splitting out Feed**: the first stage that
  draws an actual service boundary instead of scaling the monolith.
  Feed becomes its own process (`services/feed_svc`, `GET /feed` only,
  a Redis timeline, graph-free), posts-core keeps everything else
  (`Follow`, auth, the posts table, a new internal `POST /internal/
  posts:batch` feed-svc calls to hydrate post bodies), and a gateway
  (`services/gateway`) becomes the single public entrypoint, validating
  the `echo_session` cookie against the shared Redis-backed session
  store and routing `/feed` to feed-svc, everything else to posts-core.
  The post write and the timeline write are no longer one Postgres
  transaction -- they're two services against two stores -- so the same
  outbox pattern 4c's monolith worker used gets reused across the split:
  `posts-core-relay` (`services/posts_core/relay.py::relay_fanout`)
  resolves the author's current followers (it owns the social graph)
  and publishes one already-addressed `{user_id, post_id}` event per
  follower onto a new stream (`timeline:writes`); `feed-worker`
  (`services/feed_svc/worker.py`) applies each one to that user's
  timeline, idempotently, never touching Postgres or `Follow`. See
  [`docs/stages/stage-05a-split.md`](docs/stages/stage-05a-split.md) for
  what the split costs (an extra hop, two deployables, no more
  free cross-store transaction) and buys, the producer-resolves-
  recipients boundary decision, the outbox saga across services,
  eventual consistency and idempotency, why this isn't a saga with
  compensation (an append-only timeline has nothing to undo), the
  decision rules, and the known limits, and
  [`docs/stages/stage-05a-findings.md`](docs/stages/stage-05a-findings.md)
  for a real post crossing both services to reach a follower's feed, a
  deliberately planted baseline showing a naive synchronous cross-
  service write losing the timeline entry under an outage with nothing
  to retry it, and the real outbox saga surviving the identical outage,
  with exact commands and output. Run the split with:
  ```
  docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
    up -d db redis posts-core posts-core-relay feed-svc feed-worker gateway
  ```
  The gateway (port 8100) is the only published port in this profile;
  plain `docker compose up` (no override file) is still the unsplit
  monolith, unaffected by this profile's existence -- see
  `docs/stages/stage-05a-findings.md`'s "Setup" for the exact build/up
  commands used for its demo.
- **Stage 05b, circuit breaker**: 05a's one new cross-service
  call -- `GET /feed`'s hydrate request back into posts-core -- had no
  bound on how long it could take and nothing remembering whether it
  had been failing. This stage adds both: a client-side timeout
  (`HYDRATE_TIMEOUT_SECONDS`, default `2.0`) on the hydrate call itself,
  and a hand-rolled closed/open/half-open circuit breaker
  (`services/feed_svc/circuit.py::CircuitBreaker`,
  `BREAKER_FAIL_THRESHOLD` default `5`, `BREAKER_RESET_SECONDS` default
  `10.0`) that opens after enough consecutive failures and fast-fails
  without even attempting the call while open. Either path -- a
  timed-out/errored call, or an open breaker -- returns a degraded feed
  (`[{"id": post_id, "degraded": true}, ...]`, still `200`) instead of
  hanging or erroring; a healthy posts-core gets the same fully
  hydrated feed as 05a. See
  [`docs/stages/stage-05b-circuit-breaker.md`](docs/stages/stage-05b-circuit-breaker.md)
  for why a synchronous cross-service call needs a timeout, the cascade
  a timeout alone doesn't stop, the breaker's three states, why
  fast-failing while open protects both services, the degraded
  fallback, the decision rules, and the known limits (the breaker is
  in-process and per-replica; a shared breaker or a service mesh is the
  production step; bulkheads and retry-with-jitter are named as
  complementary, not built), and
  [`docs/stages/stage-05b-findings.md`](docs/stages/stage-05b-findings.md)
  for a real posts-core frozen (not stopped, so the connection hangs
  instead of refusing) and `GET /feed` bounded to the timeout instead
  of hanging, five consecutive failures tripping the breaker open and
  every read after that fast-failing without attempting the call, and
  posts-core recovering and the breaker closing automatically once the
  reset window passes, with exact commands and output. Runs on the same
  microservices profile as 05a; see
  `docs/stages/stage-05b-findings.md`'s "Setup" for the exact commands
  used for its demo.
- **Stage 05c, finding each other and tracing**: two more
  basic questions a split raises -- how a client finds the right
  service, and how to tell which log lines across which processes
  belong to the same request -- answered with a tiny env-backed service
  registry (`services/discovery.py::resolve`, mapping a logical service
  name to its URL instead of every caller hardcoding one) and a
  hand-rolled W3C-shaped distributed trace id
  (`services/tracing.py::TraceMiddleware`/`current_trace_id`/
  `propagation_header`) that the gateway mints or reuses from an
  incoming `traceparent` header, logs, and forwards on every outbound
  hop with a fresh span id, so one external request's trace id is the
  same across the gateway, feed-svc, and posts-core (the last of these
  now reachable only through a thin wrapper,
  `services/posts_core/app.py::create_posts_core_app`, that adds the
  middleware on top of the unchanged monolith app). See
  [`docs/stages/stage-05c-plumbing.md`](docs/stages/stage-05c-plumbing.md)
  for why a client needs one entrypoint instead of a URL per service,
  what service discovery is and the spectrum from this stage's fixed
  env registry to real DNS/Consul/Kubernetes-backed discovery, why a
  request crossing services is nearly undebuggable without a shared id
  and how a propagated trace id fixes that, trace versus span, the
  decision rules, and the known limits (a single-header trace, not full
  OpenTelemetry spans/sampling/a collector/a visualization UI; the env
  registry is not a real discovery system; no central log aggregation),
  and
  [`docs/stages/stage-05c-findings.md`](docs/stages/stage-05c-findings.md)
  for one real `GET /feed` through the gateway followed end to end by
  its trace id across all three services, a second request minting its
  own different trace id, and a client-supplied `traceparent` reused
  across every hop instead of being overwritten, with exact commands
  and output (and an honest account of where this environment's log
  output could, and couldn't, be captured live). Runs on the same
  microservices profile as 05a/05b; see
  `docs/stages/stage-05c-findings.md`'s "Setup" for the exact commands
  used for its demo.
- **Stage 05d, should you actually do this?** (current, Module 5
  complete): the question 05a-05c never asked -- was splitting Feed out
  the right call -- answered on Echo's own measured numbers. The same
  fanned-out `GET /feed`, timed on both topologies (the stage-01
  monolith with fan-out-on-write on, and the full microservices split),
  came out roughly 3x slower on the split (1.95ms vs 5.64ms median,
  warmed, loopback), and a working feed needs four pieces to run in the
  monolith (`app`, `worker`, `db`, `redis`) versus seven in the split
  (`gateway`, `posts-core`, `posts-core-relay`, `feed-svc`,
  `feed-worker`, `redis`, `db`). See
  [`docs/stages/stage-05d-tradeoffs.md`](docs/stages/stage-05d-tradeoffs.md)
  for the honest case for the split (the fan-out/feed is the one piece
  whose scaling needs genuinely diverge; Conway's law at larger
  org scale), the case against on Echo's own numbers (every
  cross-service call is a latency cost and a failure mode that forced
  05b's breaker and 05c's gateway/tracing to exist; a single
  transaction became a saga; more deployables and stores to monitor),
  the course's synthesis (a well-scaled modular monolith -- stages 01
  through 04e's whole toolkit -- is often the right permanent answer;
  split only the specific piece whose scaling, deploy cadence, or team
  ownership genuinely diverges, and only after the monolith has been
  pushed to its limits), the decision rules, and the known limits
  (one service split for teaching, not a real org; one laptop's
  loopback numbers, not a guarantee of any absolute millisecond
  elsewhere), and
  [`docs/stages/stage-05d-findings.md`](docs/stages/stage-05d-findings.md)
  for the full measured comparison -- the same feed working identically
  on both topologies, the 100-request latency runs, and the
  piece-by-piece operational surface count -- with exact commands and
  output. No new code this stage; see
  `docs/stages/stage-05d-findings.md`'s "Setup" for the exact commands
  used to bring up both topologies for its demo.

Module 5 (splitting the monolith into real services) is complete.
Later stages aren't built yet; this README will grow a stage map entry
as each one lands.

See
[`docs/2026-12-07-practical-system-design-course-design.md`](docs/2026-12-07-practical-system-design-course-design.md)
for the full course design, and
[`docs/course/README.md`](docs/course/README.md) for the course index that
maps each module to its stage tag and docs.
