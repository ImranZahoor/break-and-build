# Stage 02: vertical scaling

Stage 01 found a specific, named wall: the SQLAlchemy connection pool
(5 base + 10 overflow = 15 connections) filling up under concurrent load
and timing out requests. Stage 02 does not add features. It gives the
existing monolith more room to work with, three knobs at a time, and
measures what that room actually buys.

## What changed

Still one FastAPI process and one Postgres instance, same as stage 01.
The database has run as its own container since stage 01 (`db` in
`docker-compose.yml`), so putting the database on its own box was already
true going into this stage; stage 02 did not need to split anything apart
to get that. What stage 02 adds on top:

- **A tunable connection pool.** `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, and
  `DB_POOL_TIMEOUT` are now `Settings` fields (`src/echo/config.py`) that
  feed straight into `create_async_engine(...)` (`src/echo/db.py`),
  instead of SQLAlchemy's hardcoded defaults. The default values exactly
  match stage 01 (5/10/30), so nothing changes unless you set the env
  vars.
- **A bigger box, as a documented knob.** `docker-compose.yml` reads
  `APP_CPUS` / `APP_MEMORY` / `DB_CPUS` / `DB_MEMORY` for the `app` and
  `db` services, defaulting to a laptop-sized 1 cpu / 512m each. Export
  bigger values before `docker compose up` and both containers get more
  room; nothing in the Dockerfile or code needs to change.
- **More headroom on the Postgres side.** `DB_MAX_CONNECTIONS` (default
  200, up from Postgres's own default of 100) gives a bigger app pool
  somewhere to actually land. `docker-compose.yml` passes it to Postgres
  as a `command` override (`postgres -c max_connections=...`).

All three are documented together in `.env.example`, because they are not
independent: raising the pool without raising the box risks starving the
app process of CPU/memory for the connections it now holds open, and
raising the pool a lot without raising `DB_MAX_CONNECTIONS` just moves the
timeout from the app's pool to Postgres refusing new connections outright.

## What it bought, measured

Running the same stage-01 Locust scenario (1000 users, spawn rate 200,
90s) against the default config and then against a tuned config (pool
40+20, 4 cpu / 2g per container, `DB_MAX_CONNECTIONS=300`):

- Requests completed in the 90s window went from 1534 to 26429.
- The error rate dropped from 20.4% to 6.0%.
- p99 latency dropped from 85s to 37s.

Full numbers, reproduction steps, and the exact log lines are in
[`stage-02-findings.md`](./stage-02-findings.md). This is a genuine,
large win. Nobody should skip tuning the pool and sizing the box
correctly just because it is not a permanent fix.

## The decision rule

Vertical scaling buys time. It does not buy a way out.

The tuned run still hit the exact same error (`QueuePool limit ... reached,
connection timed out`), just at a bigger number: 60 connections instead of
15. The wall moved back roughly 4x. It did not disappear, because a single
process still has a ceiling on how many connections it can hold open and
how much CPU it has, no matter how generous those ceilings get. Push the
same scenario harder (more users, a slower downstream dependency, a
traffic spike) and you hit it again, now with a bigger bill for the box
you are paying for even when load is low.

Worse: tuning revealed a second wall directly behind the first one. With
the pool no longer the bottleneck, the `app` container's own CPU
allocation climbed to roughly 80% of its 4 cores under load, almost
entirely from `/auth/signup` and `/auth/login` doing Argon2 password
hashing on a single uvicorn worker process, while the `db` container sat
at single-digit CPU percent the whole time. Giving Postgres more
`max_connections` and more CPU did nothing for this, because Postgres was
never the bottleneck. The single app process was, twice over.

That is the rule for this stage: if a load test shows one process or one
box maxed out, check whether a bigger process/box actually clears it, but
treat that as a stopgap with a number attached (this box clears N
users; the next spike past N needs the same fix again), not as the fix.

## The single point of failure that motivates stage 03

Everything in stage 02 is still one `app` process and one `db` instance.
That means:

- One process crash, deploy, or OOM kill takes the whole app down. There
  is no second instance to take over.
- The app's CPU ceiling scales with the box you rent, but a single
  process cannot use more cores than the event loop plus its thread pool
  can keep busy; past a point, a bigger box stops translating into more
  throughput for CPU-bound work like password hashing.
- Scaling the database vertically (more `max_connections`, more CPU) does
  not help a wall that lives in the app process, as this stage's own
  measurement showed.

Module 3 (horizontal scaling) runs several copies of the app behind a
load balancer instead of one bigger copy. That is also exactly where
stage 01's two deliberate in-process assumptions, sessions living in a
dict on `app.state` and media saved to local disk, stop being free
simplifications and have to be replaced for real: two app instances do
not share logins or uploaded files unless something outside either
process holds that state. Horizontal scaling is the next stage because
it is the first one that actually removes a single point of failure
instead of making it bigger.
