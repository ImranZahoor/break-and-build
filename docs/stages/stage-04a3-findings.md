# Stage 04a3 findings: pool exhaustion from a slow query, and the bound fixing it

This is the raw material for the Module 4a.3 lesson: real pool exhaustion
driven through the running app, caused by a slow query holding
connections, and `DB_STATEMENT_TIMEOUT_MS` shown closing it. Everything
below is from real runs on this machine. Exact timings (seconds, request
counts) are illustrative, not guarantees; the shape and the mechanism are
the reproducible part.

Pool capacity for all runs: `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=10` (15
connections total), `DB_POOL_TIMEOUT=6` (lowered from the 30s default only
to keep this demo fast; the mechanism is the same at any value).

## Setup: the app really does work through Toxiproxy

Task 1 added Toxiproxy but only verified the proxied path with a raw
`psql` client. First, with the proxy's toxic list empty (plain
passthrough) and the app's `DATABASE_URL` pointed at
`toxiproxy:5432` instead of `db:5432`, the normal path was re-checked
through the app itself:

```
curl -s http://localhost:8000/healthz
curl -s -c cj.txt -X POST http://localhost:8000/auth/signup \
  -H 'Content-Type: application/json' \
  -d '{"username":"proxy_check_user","password":"proxycheck123"}'
curl -s -c cj.txt -X POST http://localhost:8000/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"proxy_check_user","password":"proxycheck123"}'
curl -s -b cj.txt http://localhost:8000/feed
curl -s -b cj.txt -X POST http://localhost:8000/posts -F "body=hello through toxiproxy"
```

```
{"status":"ok"}
{"id":7,"username":"proxy_check_user"}  [201]
{"id":7,"username":"proxy_check_user"}  [200]
[]  [200]
{"id":9,"body":"hello through toxiproxy","image_url":null,"like_count":0}  [201]
```

Signup, login, feed, and post all work normally through the app with the
proxy in the path and no toxic active. The proxy is transparent until a
toxic is added; this closes the Task 1 review note.

## Part 1: a slow query exhausts the pool, and takes a fast endpoint down with it

For this part the app's `REPLICA_DATABASE_URL` was also left unset so
every route, read or write, shares the one pool being measured (the
compose default splits reads onto a second pool against the replica,
which would obscure which pool ran out).

A 2000ms latency toxic was added to the proxy, delaying every byte
Postgres sends back:

```
curl -s -X POST http://localhost:8474/proxies/echo-db/toxics \
  -d '{"name": "slow-query", "type": "latency", "attributes": {"latency": 2000, "jitter": 0}}'
```

Then 25 concurrent requests to `GET /feed` (an ordinary, normally
sub-millisecond read) and, in the same burst, 5 concurrent requests to
`GET /healthz` (which never touches the database):

```
feed   1  code=000  dur=15.05s    (curl gave up at --max-time 15, no response yet)
feed   3  code=200  dur=6.09s
feed   9  code=200  dur=10.10s
feed  15  code=500  dur=6.10s
feed  18  code=500  dur=6.09s
feed  19  code=500  dur=6.08s
feed  20  code=500  dur=6.10s
feed  21  code=500  dur=6.09s
feed  22  code=500  dur=6.09s
feed  23  code=500  dur=6.09s
feed  24  code=500  dur=6.09s
feed  25  code=500  dur=6.09s
feed  5   code=500  dur=6.11s
... (12 more feed requests still code=000 when curl's own 15s timeout fired)

healthz  1  code=200  dur=0.037s
healthz  2  code=200  dur=0.036s
healthz  3  code=200  dur=0.039s
healthz  4  code=200  dur=0.038s
healthz  5  code=200  dur=0.037s
```

Of 25 `/feed` requests: 3 eventually succeeded, 10 failed outright, and
12 never got a response within the 15s client timeout. The app log for
every one of the 10 failures is the same `sqlalchemy` error:

```
sqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 10 reached, connection timed out, timeout 6.00
```

All 5 of the `/healthz` requests, fired in the same burst, came back in
under 40ms the whole time. `/healthz` never touches the database; the
only thing that broke was the thing waiting on a connection. A normally
instant, ordinary read endpoint became the one failing, which is the
point: the latency did not make the database slow, it made every
round trip to it slow, and that was enough to occupy every pool slot and
leave nothing for anyone else.

## Part 2: a genuinely stuck query, before and after a statement timeout

Network latency delays the response but never makes Postgres itself slow
to execute, so `DB_STATEMENT_TIMEOUT_MS` (which bounds Postgres's own
execution time) would do nothing against the toxic above -- the timer it
starts only runs while the server is actually working, and the server in
Part 1 finished instantly every time. To show the fix against something
it actually fixes, Part 2 uses a real stuck query instead: a raw `psql`
session takes an `ACCESS EXCLUSIVE` lock on the `follows` table and holds
it for 12 seconds before committing:

```
docker exec -d break-and-build-db-1 psql -U echo -d echo -c \
  "BEGIN; LOCK TABLE follows IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(12); COMMIT;"
```

`GET /feed` joins `follows`, so every feed read now genuinely blocks on
Postgres's own lock manager for as long as the lock is held -- this is a
real slow/stuck query, not a network artifact. While the lock was held,
20 concurrent `/feed` requests were fired, plus one `/auth/signup` probe
(a write that never touches `follows`) and one `/healthz` probe.

### Before: `DB_STATEMENT_TIMEOUT_MS=0` (default, off)

```
feed  (15 of 20)   code=200  dur=~11.0s   (held until the lock released)
feed  (5 of 20)    code=500  dur=~6.1s    (pool timeout -- no free slot)
signup_probe       code=500  dur=6.16s    (pool timeout -- unrelated write, starved anyway)
healthz_probe      code=200  dur=0.058s
```

```
sqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 10 reached, connection timed out, timeout 6.00
```
(6 occurrences in the app log: the 5 failed `/feed` requests plus the
signup probe.)

Every one of the 15 connections the pool could open was checked out and
stuck waiting on the lock for the entire 11 seconds. The other 5 `/feed`
requests, and the completely unrelated signup write, had nowhere to go
and timed out waiting for a slot that was never going to free up in
time. `/healthz` was the only thing unaffected, because it is the only
thing here that never asks the pool for a connection. The total time for
everything to settle was bounded by the lock duration, about 11 seconds.

### After: `DB_STATEMENT_TIMEOUT_MS=2000`

Same lock, same 20 `/feed` requests, same signup and healthz probes,
with only the statement timeout changed:

```
feed  (15 of 20)   code=500  dur=~2.1s   (cancelled by Postgres, connection freed)
feed  (5 of 20)    code=500  dur=~4.1s   (grabbed a freed slot, then also cancelled)
signup_probe       code=201  dur=2.12s   (succeeded -- a slot freed up in time)
healthz_probe      code=200  dur=0.033s
```

```
asyncpg.exceptions.QueryCanceledError: canceling statement due to statement timeout
```
(20 occurrences -- every `/feed` request, because every one of them was
genuinely blocked by a real lock that the timeout cannot remove.)

Every `/feed` request still failed. The lock is real; nothing but
releasing it or waiting it out lets a feed read through, and a statement
timeout cannot change that. What changed is how long failing took and
what it did to the rest of the app: instead of holding a connection for
the lock's entire duration, Postgres cancelled each blocked query after
2 seconds and returned its connection to the pool. That kept slots
cycling free every couple of seconds instead of being gone for 11, which
is exactly what let the unrelated signup probe through in 2.12 seconds
instead of timing out at 6. Total wall time for the whole burst dropped
from about 11 seconds to about 4, bounded by the timeout, not by the
lock.

## Reading these two runs side by side

| | before (no timeout) | after (2000ms timeout) |
|---|---|---|
| time for `/feed` to fail/succeed | ~6-11s | ~2-4s |
| unrelated `/auth/signup` write | fails (pool timeout, 6.16s) | succeeds (201, 2.12s) |
| `/healthz` | unaffected (0.06s) | unaffected (0.03s) |
| total burst settle time | ~11s (bounded by the lock) | ~4s (bounded by the timeout) |
| app log | `sqlalchemy.exc.TimeoutError` (pool exhausted) | `QueryCanceledError` (query cancelled) |

The feed read itself never succeeds in either run, because the thing
blocking it, the lock, is real and a timeout does not remove it. The
difference is blast radius: without a bound, one stuck query occupies a
connection for as long as it stays stuck, and with enough concurrent
stuck queries that is every connection, so even requests that have
nothing to do with the stuck query -- the signup probe -- start failing.
With a bound, the stuck query still fails, but it fails fast and lets
go of its connection, so the pool keeps circulating and unrelated work
keeps getting served.

## Reproducing this

1. `docker compose up -d db db-replica toxiproxy app`, confirm
   `/healthz` and a signup/login/feed/post cycle work with the app's
   `DATABASE_URL` pointed at `toxiproxy:5432` and the toxic list empty.
2. For Part 1: set `DATABASE_URL` to `toxiproxy:5432` and leave
   `REPLICA_DATABASE_URL` unset so one pool handles everything, add the
   2000ms latency toxic, log in once, then fire ~25 concurrent
   `GET /feed` requests alongside a few `GET /healthz` requests. Remove
   the toxic afterward (`DELETE /proxies/echo-db/toxics/slow-query`).
3. For Part 2: with the toxic removed, run with `DB_STATEMENT_TIMEOUT_MS`
   unset (0), start a 12s `LOCK TABLE follows IN ACCESS EXCLUSIVE MODE`
   in a background `psql` session, and fire ~20 concurrent `GET /feed`
   requests plus one `POST /auth/signup` and one `GET /healthz`. Then
   repeat with `DB_STATEMENT_TIMEOUT_MS=2000` set on the app and a fresh
   12s lock, and compare.
4. Restore `docker-compose.yml`'s defaults (`DATABASE_URL` direct to
   `db`, `REPLICA_DATABASE_URL` set to `db-replica`,
   `DB_STATEMENT_TIMEOUT_MS` unset/0) before relying on any other stage's
   demo or the test suite.
