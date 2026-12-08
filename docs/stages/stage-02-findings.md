# Stage 02 findings: what vertical scaling buys, and where it stops

This is the raw material for the Module 2 lesson: the same Locust scenario
and the same named break as stage 01 (`docs/stages/stage-01-findings.md`),
run twice against two configurations, to see whether tuning the pool and
giving the box more room actually moves the wall, and what shows up once it
does.

## Setup

Both runs use the exact stage-01 scenario against the exact stage-01 break
point (1000 users, spawn rate 200, 90s), so the comparison is apples to
apples:

```
docker compose up -d
docker compose exec locust locust -f /mnt/locust/locustfile.py \
  --host http://app:8000 --headless -u 1000 -r 200 -t 90s
```

- Run (a), stage-01 default: `DB_POOL_SIZE=5 DB_MAX_OVERFLOW=10` (pool 5+10,
  15 connections max per app instance), `APP_CPUS=1 APP_MEMORY=512m
  DB_CPUS=1 DB_MEMORY=512m`, `DB_MAX_CONNECTIONS=200`. This is what
  `docker compose up -d` gives you with no env overrides.
- Run (b), tuned: `DB_POOL_SIZE=40 DB_MAX_OVERFLOW=20` (pool 40+20, 60
  connections max per app instance), `APP_CPUS=4 APP_MEMORY=2g DB_CPUS=4
  DB_MEMORY=2g`, `DB_MAX_CONNECTIONS=300`. Brought up with:
  ```
  DB_POOL_SIZE=40 DB_MAX_OVERFLOW=20 DB_POOL_TIMEOUT=30 \
  APP_CPUS=4 APP_MEMORY=2g DB_CPUS=4 DB_MEMORY=2g DB_MAX_CONNECTIONS=300 \
  docker compose up -d
  ```

Both runs confirmed their config actually took effect before the load test:
`docker exec <app> python -c "from echo.config import Settings; s =
Settings(); print(s.db_pool_size, s.db_max_overflow, s.db_pool_timeout)"`,
`docker inspect <container>` for `HostConfig.NanoCpus` / `HostConfig.Memory`,
and `SHOW max_connections;` against Postgres. (This caught a real mistake
mid-measurement: the first tuned run used a Docker image built before the
Task 1 pool-config code landed, so the pool was silently still 5+10 despite
the env vars being set. Rebuilding with `docker compose build app` before
the tuned run fixed it; the numbers below are all from the rebuilt image.)

This ran on a single laptop with roughly two dozen unrelated Docker
containers from other projects sharing the same Docker daemon, same as
stage 01. The absolute numbers below are lower than stage 01's own run on
a quieter moment on the same machine. The mechanism (what breaks, and in
what order) is the reproducible part; the exact req/s and millisecond
figures are illustrative, not a clean benchmark.

## Run (a): stage-01 default, baseline box

```
Aggregated   1534 reqs   313 failures (20.40%)   RPS ~17-23 (sustained during ramp)
p50=11000ms  p90=61000ms  p95=75000ms  p98=83000ms  p99=85000ms  max=87481ms
```

Same root cause as stage 01, confirmed straight from the app container's
logs (272 occurrences during this run):

```
sqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 10 reached,
connection timed out, timeout 30.00
```

This is stage 01's wall, reproduced on this machine as a control before
touching any knob.

## Run (b): tuned pool, bigger box

```
Aggregated   26429 reqs   1585 failures (6.00%)   RPS peaked ~728 (sustained during ramp)
p50=210ms  p90=6800ms  p95=18000ms  p98=30000ms  p99=37000ms  p99.9=49000ms  max=56335ms
```

The win is real and it is large: roughly 30x more completed requests in the
same 90 seconds, the error rate dropped from 20.4% to 6.0%, and p99 dropped
from 85s to 37s. Tuning the pool and giving both containers more room buys
a lot of headroom.

It did not remove the wall. The app log shows the identical error, just at
a bigger number (285 occurrences during this run):

```
sqlalchemy.exc.TimeoutError: QueuePool limit of size 40 overflow 20 reached,
connection timed out, timeout 30.00
```

At 1000 concurrent users, even 60 connections per app instance (40 base +
20 overflow) runs out. The pool got 4x bigger; the wall moved back, it did
not go away. Postgres's own `max_connections=300` was never the limiting
factor here, since one app instance only ever opens up to 60 of those 300
regardless of how long it holds them.

### The new ceiling: app CPU, not the database

Sampling `docker stats` every 5s during a follow-up run at the same tuned
config (1000 users, 60s) shows where the room actually went:

```
break-and-build-app-1   cpu ~300-330% (of 400%, its 4-cpu allocation)
break-and-build-db-1    cpu ~4-12%   (of 400%, its 4-cpu allocation)
```

The app container sits near its allocated ceiling (roughly 80% of 4 cores)
while Postgres is nearly idle. That is the second wall, directly beneath
the pool: `/auth/signup` and `/auth/login` still carry Argon2 password
hashing on a single uvicorn worker process, and under 1000 concurrent
users that work alone is enough to saturate the box's CPU allocation.
Signup averaged ~25.4s even in the tuned run, barely better than stage 01,
because it is still one process doing the hashing no matter how many
connections the pool allows or how much memory the container has.

Giving the database more `max_connections` and more CPU did nothing here,
because the database was never the bottleneck. The single app process was,
twice over: once at the connection pool, and again at its own CPU
allocation for the CPU-bound parts of the request path.

## Reproducing this

1. `docker compose build app` (make sure the image matches the current
   code; stale images silently keep old pool defaults).
2. Bring up run (a): `docker compose up -d` with no env overrides, then run
   the headless Locust command above.
3. Read the result off the Locust console (or `--csv`), and check
   `docker compose logs app` for the exact `QueuePool limit of size 5
   overflow 10` line.
4. Bring up run (b): `docker compose down`, then `DB_POOL_SIZE=40
   DB_MAX_OVERFLOW=20 DB_POOL_TIMEOUT=30 APP_CPUS=4 APP_MEMORY=2g
   DB_CPUS=4 DB_MEMORY=2g DB_MAX_CONNECTIONS=300 docker compose up -d`,
   confirm the new settings actually took (see Setup above), then run the
   same headless Locust command again.
5. Compare the Locust console output and `docker compose logs app` for the
   `QueuePool limit of size 40 overflow 20` line.
6. To see the CPU story, run `docker stats break-and-build-app-1
   break-and-build-db-1` in one terminal while the Locust run is active in
   another.

## Summary

| | run (a) default | run (b) tuned |
|---|---|---|
| pool | 5+10 (15 max) | 40+20 (60 max) |
| box | 1 cpu / 512m each | 4 cpu / 2g each |
| max_connections | 200 | 300 |
| requests in 90s | 1534 | 26429 |
| error rate | 20.40% | 6.00% |
| p99 | 85000ms | 37000ms |
| wall hit | QueuePool (15) | QueuePool (60), then app CPU |

Tuning pushed the same named wall back by roughly 4x in capacity and cut
the error rate by more than 3x. It did not remove the wall, and it
revealed a second one directly behind it that is in the app process, not
the database. Numbers above are illustrative for this machine and this
run; the pattern (pool exhaustion pushed back, app CPU saturates next,
database stays idle) is the part worth trusting.
