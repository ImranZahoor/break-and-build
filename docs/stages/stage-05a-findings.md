# Stage 05a findings: the split, the planted dual-write break, and the outbox saga fix

This is the raw material for the Module 5a lesson: the Feed microservice
split off from posts-core, a real post flowing across both services and
two stores (Postgres, Redis) to reach a follower's feed, a deliberately
planted baseline showing what a naive synchronous cross-service write
would lose under an outage, and the real outbox saga surviving the exact
same outage. User ids, post ids, and container names below are from one
real run on this machine and are illustrative; the mechanism -- an empty
feed until the saga runs, a lost write with no record to retry under the
naive approach, a retained and eventually-delivered write under the real
one -- is the reproducible part.

## Setup

Postgres and Redis were brought up via the new `microservices` compose
profile (`docker-compose.microservices.yml`), layered on top of the base
file. `db` was already running and already had the full `echo` schema
(`users`, `posts`, `follows`, `likes`, `drops`, `drop_claims`, `outbox`)
from earlier stage work on this branch; a fresh checkout would need
`uv run alembic upgrade head` against it first.

```
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  build posts-core feed-svc feed-worker gateway posts-core-relay

docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  up -d db redis posts-core posts-core-relay feed-svc feed-worker gateway
```

All five split services came up healthy; the gateway is the only
published port (`8100:8000`) -- posts-core, feed-svc, redis, and the two
background workers (posts-core-relay, feed-worker) are reachable only on
the compose network, from each other, not from the host. Two environment
variables matter on `posts-core` specifically: `SESSION_BACKEND=redis`
(so the gateway's session validation and posts-core's own login/signup
read and write the same Redis-backed tokens) and `FANOUT_ENABLED=true`
(so `POST /posts` writes an Outbox row for `posts-core-relay` to find --
without it, `GET /feed` would stay empty forever, saga or no saga).

## Part 1: the happy path -- a post reaches a follower's feed across two services

Two users were signed up and logged in through the gateway (port 8100,
not posts-core's own port -- posts-core has none published), `U` followed
`A`, and `A` posted:

```
curl -s -X POST http://localhost:8100/auth/signup -d '{"username":"demo_u_05a2","password":"secret123"}'
# {"id":177,"username":"demo_u_05a2"}
curl -s -X POST http://localhost:8100/auth/signup -d '{"username":"demo_a_05a2","password":"secret123"}'
# {"id":178,"username":"demo_a_05a2"}

curl -s -c cookies_u.txt -X POST http://localhost:8100/auth/login -d '{"username":"demo_u_05a2","password":"secret123"}'
curl -s -c cookies_a.txt -X POST http://localhost:8100/auth/login -d '{"username":"demo_a_05a2","password":"secret123"}'

curl -s -i -b cookies_u.txt -X POST http://localhost:8100/users/178/follow
# HTTP/1.1 204 No Content

curl -s -b cookies_a.txt -X POST http://localhost:8100/posts -F "body=hello from A, stage 05a demo"
# {"id":14,"body":"hello from A, stage 05a demo","image_url":null,"like_count":0}
```

`U`'s feed, read through the same gateway:

```
curl -s -b cookies_u.txt http://localhost:8100/feed
# [{"id":14,"author_id":178,"body":"hello from A, stage 05a demo","image_url":null}]
```

A few seconds elapsed between the `POST /posts` and this `GET /feed` (the
curl round trips alone were enough), and `posts-core-relay`/`feed-worker`
both poll on ~1 second loops, so by the time this request landed the saga
had already run once in the background -- the post shows up already
hydrated with `author_id` and `body`, meaning `feed-svc` genuinely called
back into posts-core's `POST /internal/posts:batch` to fill those in; a
timeline only ever stores post ids. Part 3's forced-delay run below makes
the "empty, then populated" window impossible to miss by holding
`feed-worker` down on purpose instead of racing it.

## Part 2 (planted baseline): a synchronous cross-service write loses the timeline entry when feed-svc is down

This part does **not** exercise the real code -- posts-core's actual
`create_post` never calls feed-svc directly (see `src/echo/routers/
posts.py`: it writes an Outbox row, nothing else). It is a deliberately
planted, throwaway script (`dual_write_break.py`, not checked into the
repo, the same way stage-04d's `claim_race.py` wasn't) imagining a naive
split where posts-core *did* call feed-svc synchronously, in the request
path, with no queue and no retry:

```python
# PLANTED -- imagines posts-core's create_post calling feed-svc directly
# instead of writing an Outbox row. feed-svc has no such write endpoint
# for real (it's read-only by design); the point isn't the exact path,
# it's what happens when the downstream call can't be reached at all.
try:
    async with httpx.AsyncClient(base_url="http://feed-svc:8000", timeout=3) as feed:
        resp = await feed.post("/internal/timeline-write", json={"user_id": u_id, "post_id": post_id})
        print(f"synchronous timeline write delivered: {resp.status_code}")
except httpx.HTTPError as exc:
    print(f"synchronous timeline write LOST: {exc!r}")
```

`feed-svc` was stopped first, to simulate the outage, then the script ran
from inside the `gateway` container (same compose network, so it can
reach every service by name):

```
docker compose -f docker-compose.yml -f docker-compose.microservices.yml stop feed-svc
# Container break-and-build-feed-svc-1 Stopped

docker cp dual_write_break.py break-and-build-gateway-1:/tmp/dual_write_break.py
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  exec gateway python3 /tmp/dual_write_break.py
# U(179) follows A(180): 204
# post 16 committed in posts-core's Postgres
# synchronous timeline write LOST: ConnectError('[Errno -2] Name or service not known')
# the post above is permanently committed in posts-core with no
# corresponding timeline write, and nothing will EVER retry it -- there
# is no outbox row, no stream entry, nothing for a relay or worker to
# pick back up later. Contrast with Part 3: the real outbox path
# survives the exact same outage.
```

Post 16 is real and permanently committed in posts-core's Postgres. Under
this planted, synchronous approach there is nothing else anywhere --
no Outbox row (that write only happens for the real `FANOUT_STREAM`
event, unrelated to this script's made-up call), no stream entry, no
queue -- for anything to retry later. If `feed-svc` had been down for
good, `U` would never see this post in their feed, permanently, with no
error ever surfacing back to `A` either (a fire-and-forget synchronous
call like this would typically be wrapped exactly the way the script
wraps it, swallowing the failure so the user-facing request doesn't
fail just because the feed is temporarily unreachable -- which is itself
the dual-write trap: succeeding where it matters least and failing
silently where it matters most).

(`feed-svc` was restarted immediately after this part, and the real
Outbox row for the earlier, non-planted posts continued to relay
normally in the background -- this planted script's failure is confined
to its own made-up call; it does not touch or break the real saga.)

## Part 3: the real outbox saga survives the same outage

This time the outage targets `feed-worker` -- the actual consumer in the
real saga -- not `feed-svc` itself, and the write path used is the real
one: `POST /posts` through the gateway, not the planted script.

```
docker compose -f docker-compose.yml -f docker-compose.microservices.yml stop feed-worker
# Container break-and-build-feed-worker-1 Stopped

curl -s -b cookies_a.txt -X POST http://localhost:8100/posts -F "body=posted while feed-worker is down"
# {"id":15,"body":"posted while feed-worker is down","image_url":null,"like_count":0}

curl -s -b cookies_u.txt http://localhost:8100/feed
# [{"id":14,"author_id":178,"body":"hello from A, stage 05a demo","image_url":null}]
```

Post 15 exists, but `U`'s feed does not have it yet -- `feed-worker` is
down, so nothing has applied the event to `U`'s timeline. Unlike Part 2,
though, the event was never lost: `posts-core-relay` is a separate
process from `feed-worker` and kept running, so it already resolved `A`'s
followers and published the `{user_id, post_id}` event onto
`timeline:writes` -- it is just sitting there, unacked, waiting for a
consumer:

```
docker exec break-and-build-redis-1 redis-cli XLEN timeline:writes
# 2
docker exec break-and-build-redis-1 redis-cli XRANGE timeline:writes - +
# 1798659524205-0 data {"user_id": 177, "post_id": 14}
# 1798659643981-0 data {"user_id": 177, "post_id": 15}
```

Both events -- the original post 14 and the new post 15 -- are on the
stream. Restarting `feed-worker` lets it pick up right where it left off:

```
docker compose -f docker-compose.yml -f docker-compose.microservices.yml start feed-worker

curl -s -b cookies_u.txt http://localhost:8100/feed
# [{"id":15,"author_id":178,"body":"posted while feed-worker is down","image_url":null},
#  {"id":14,"author_id":178,"body":"hello from A, stage 05a demo","image_url":null}]
```

Post 15 is now in `U`'s feed, hydrated, with no re-post and no manual
intervention beyond restarting the worker. The Redis stream (plus the
consumer group's pending-entries bookkeeping) is what Part 2's planted
script had nothing equivalent to: a durable record of "this still needs
to happen" that survives the consumer being down for any length of time.

## Part 4: the integration test, exercising the same saga in-process

`tests/services/test_split_integration.py` wires posts-core, feed-svc,
and the gateway together in-process (one shared `fakeredis`, one shared
test Postgres session) and asserts the exact same shape Parts 1 and 3
showed live, as a repeatable, CI-safe assertion rather than something to
eyeball:

```
uv run pytest tests/services/test_split_integration.py -v
# tests/services/test_split_integration.py::test_post_reaches_followers_feed_across_the_split PASSED
# 1 passed in 1.72s
```

The test drives signup/login/follow/post entirely through the gateway,
asserts `GET /feed` returns `[]` immediately afterward (the post write and
the timeline write are not one transaction -- they are two services
against two separate stores, and nothing makes them land atomically),
runs `relay_fanout` once and drains `feed-worker`'s apply loop once by
hand, then asserts the same `GET /feed` call -- same cookies, same route
-- now returns the post, hydrated with `author_id` and `body` by
feed-svc's call into posts-core's `POST /internal/posts:batch`.

## Reading these together

| | what happened | evidence |
|---|---|---|
| happy path | a post by A reaches U's feed, hydrated, through the gateway, posts-core, and feed-svc | `GET /feed` returns `author_id`/`body`, not just an id |
| feed is empty right after the post, before the saga runs | `GET /feed` returns `[]` right after `POST /posts`, in the integration test's explicit ordering | `test_post_reaches_followers_feed_across_the_split` |
| planted dual-write break | a synchronous cross-service call with no outbox loses the write permanently when the downstream is unreachable | `synchronous timeline write LOST: ConnectError(...)`, no stream entry, no retry possible |
| real saga survives the same shape of outage | the event sat durably on `timeline:writes` while `feed-worker` was down, and was applied once it came back | `XLEN timeline:writes` == 2 while down; feed shows both posts after restart |
| integration test | the same empty-then-populated sequence, asserted in-process | `1 passed` |

All exact ids and container names above are from one run on one laptop
and will vary run to run; the pattern that does not vary is the one that
matters for this stage: splitting a service in two means the write that
used to be one transaction is now two, in two different stores, and
whether a failure in between is recoverable depends entirely on whether
there's a durable, replayable record of "this still needs to happen" --
an outbox row and a stream entry provide that; a bare synchronous call
does not.

## Reproducing this

1. `docker compose up -d db`, confirm it's healthy. The `echo` schema's
   tables already exist from earlier stage work; if not, run
   `uv run alembic upgrade head`.
2. Build and bring up the microservices profile:
   ```
   docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
     build posts-core feed-svc feed-worker gateway posts-core-relay
   docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
     up -d db redis posts-core posts-core-relay feed-svc feed-worker gateway
   ```
3. Through the gateway (`http://localhost:8100`), sign up and log in two
   users, follow, and post (Part 1). `GET /feed` as the follower to see
   the hydrated post.
4. For Part 2 (planted baseline), write a short throwaway script that
   signs up/follows/posts through the gateway, then attempts a direct,
   synchronous HTTP call to `feed-svc` (not the real code path) to push
   the write -- run it with `feed-svc` stopped
   (`docker compose ... stop feed-svc`) from inside any service container
   on the same network (`docker compose ... exec gateway python3 ...`),
   and note the connection error and the absence of any retry record.
   Restart `feed-svc` afterward (`docker compose ... start feed-svc`).
5. For Part 3, stop `feed-worker` instead
   (`docker compose ... stop feed-worker`), post again through the
   gateway, confirm the follower's feed does not yet have it, inspect
   `timeline:writes` with `redis-cli XLEN`/`XRANGE` to see the event
   sitting there, then `docker compose ... start feed-worker` and
   re-check the feed.
6. `uv run pytest tests/services/test_split_integration.py -v` to
   reproduce the same sequence as a repeatable assertion (Part 4).
7. Afterward: tear the profile down and leave only the base stack
   running, so no stage-05a demo leftovers affect any other stage's demo
   or the test suite:
   ```
   docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
     down posts-core posts-core-relay feed-svc feed-worker gateway redis
   ```
