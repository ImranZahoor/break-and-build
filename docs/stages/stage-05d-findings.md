# Stage 05d findings: monolith versus split, measured

This is the raw material for the Module 5d lesson: the same hydrated
feed served by two topologies -- the stage-01 monolith with fan-out-on-write
turned on, and the stage-05a/b/c split through the gateway -- timed under
the same one-post scenario, plus a plain count of what each topology
actually runs. The latency numbers below are from one run on this machine
and are illustrative, not a guarantee of any absolute number on different
hardware; the direction and rough magnitude of the delta is the
reproducible part.

## Setup

Both topologies were brought up live on this machine, one at a time (both
publish the same host ports the base stack and the microservices profile
normally use, so they do not coexist on 8000 the way 05a-05c also assumed
each one runs alone). `db` was already up from earlier stage work.

**Monolith, with fan-out-on-write turned on.** The base `app` service
(`echo.main:app`, port 8000) does not set `FANOUT_ENABLED` or `REDIS_URL`
by default -- those only exist in `docker-compose.horizontal.yml`'s
`app1`/`app2` and the `worker` service's own environment block. To run
the plain single-process `app` with fan-out-on-write (so its `GET /feed`
serves a precomputed+hydrated timeline the same way the split does,
instead of the stage-01 read-time join), a small environment-only compose
override is enough -- no edit to any committed compose file, nothing
committed:

```yaml
# /tmp/echo-fanout-override.yml -- not committed, measurement-only
services:
  app:
    environment:
      REDIS_URL: redis://redis:6379/0
      FANOUT_ENABLED: "true"
      # db-replica's streaming replication isn't actually connected in
      # this environment (pg_stat_replication was empty -- the replica
      # never received the just-created rows), which is an orthogonal
      # stage-04e concern, not part of the monolith-vs-split question
      # this measurement is after. Pointing the replica DSN at the
      # primary makes get_user_aware_read_session's primary/replica
      # routing a no-op, so reads are never served a spurious 401 from
      # unrelated replication lag.
      REPLICA_DATABASE_URL: postgresql+asyncpg://echo:echo@db:5432/echo
    depends_on:
      redis:
        condition: service_healthy
```

```
docker compose -f docker-compose.yml -f docker-compose.horizontal.yml \
  -f /tmp/echo-fanout-override.yml --profile fanout \
  up -d db db-replica redis app worker
```

(`db-replica` is only there because `app`'s hardcoded `depends_on`
requires it to exist and be healthy; it is not part of the monolith's
*needed* operational surface for a fanned-out feed -- see Part 3.)

**Split, the `microservices` profile**, same as 05a-05c:

```
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  build posts-core feed-svc feed-worker gateway posts-core-relay
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  up -d db redis posts-core posts-core-relay feed-svc feed-worker gateway
```

As in every prior stage's findings, the gateway's (and the monolith's)
signup/login curls need an explicit `-H "Content-Type: application/json"`
-- without it curl's `-d` sends the body as
`application/x-www-form-urlencoded` and the pydantic body parser rejects
it.

## Part 1: the same feed works on both

**Monolith** (port 8000, fan-out-on-write on):

```
curl -s -X POST http://localhost:8000/auth/signup -H "Content-Type: application/json" \
  -d '{"username":"demo_u_05d_mono","password":"secret123"}'
# {"id":187,"username":"demo_u_05d_mono"}
curl -s -X POST http://localhost:8000/auth/signup -H "Content-Type: application/json" \
  -d '{"username":"demo_a_05d_mono","password":"secret123"}'
# {"id":188,"username":"demo_a_05d_mono"}

curl -s -c cookies_u.txt -X POST http://localhost:8000/auth/login -H "Content-Type: application/json" \
  -d '{"username":"demo_u_05d_mono","password":"secret123"}'
curl -s -c cookies_a.txt -X POST http://localhost:8000/auth/login -H "Content-Type: application/json" \
  -d '{"username":"demo_a_05d_mono","password":"secret123"}'

curl -s -i -b cookies_u.txt -X POST http://localhost:8000/users/188/follow
# HTTP/1.1 204 No Content

curl -s -b cookies_a.txt -X POST http://localhost:8000/posts -F "body=hello from A, stage 05d monolith demo"
# {"id":20,"body":"hello from A, stage 05d monolith demo","image_url":null,"like_count":0}
```

A few seconds later, once the worker processed the fanout job:

```
curl -s -b cookies_u.txt http://localhost:8000/feed
# [{"id":20,"author_id":188,"body":"hello from A, stage 05d monolith demo","image_url":null}]
```

**Split** (gateway, port 8100), the identical sequence:

```
curl -s -X POST http://localhost:8100/auth/signup -H "Content-Type: application/json" \
  -d '{"username":"demo_u_05d_split","password":"secret123"}'
# {"id":189,"username":"demo_u_05d_split"}
curl -s -X POST http://localhost:8100/auth/signup -H "Content-Type: application/json" \
  -d '{"username":"demo_a_05d_split","password":"secret123"}'
# {"id":190,"username":"demo_a_05d_split"}

curl -s -c cookies_u.txt -X POST http://localhost:8100/auth/login -H "Content-Type: application/json" \
  -d '{"username":"demo_u_05d_split","password":"secret123"}'
curl -s -c cookies_a.txt -X POST http://localhost:8100/auth/login -H "Content-Type: application/json" \
  -d '{"username":"demo_a_05d_split","password":"secret123"}'

curl -s -i -b cookies_u.txt -X POST http://localhost:8100/users/190/follow
# HTTP/1.1 204 No Content

curl -s -b cookies_a.txt -X POST http://localhost:8100/posts -F "body=hello from A, stage 05d split demo"
# {"id":21,"body":"hello from A, stage 05d split demo","image_url":null,"like_count":0}
```

A few seconds later, once the saga ran (posts-core-relay -> redis ->
feed-worker):

```
curl -s -b cookies_u.txt http://localhost:8100/feed
# [{"id":21,"author_id":190,"body":"hello from A, stage 05d split demo","image_url":null}]
```

Both topologies return the same shape: the post's `id`, `author_id`,
`body`, and `image_url`, fully hydrated, no extra round trip required from
the client. From the outside, a client cannot tell which topology served
either response -- the difference is entirely in what happened behind
`GET /feed` to produce it, which is what Part 2 measures and Part 3
counts.

## Part 2: feed-read latency, monolith versus split

A warmed `GET /feed`, 100 sequential requests, same logged-in user, same
one-post feed, on each topology. The throwaway script (not committed):

```python
# /tmp/feed_latency.py -- not committed, measurement-only
"""Times N sequential GET /feed requests against a given base URL using the
session cookie from a cookies file produced by a prior login curl, and
reports min/mean/median/p95/max in milliseconds.

Usage: python feed_latency.py <base_url> <cookies_file> [n]
"""
import statistics, sys, time, urllib.request

base_url, cookies_file = sys.argv[1], sys.argv[2]
n = int(sys.argv[3]) if len(sys.argv) > 3 else 100

# Pull the echo_session value straight out of curl's Netscape-format cookie
# file -- http.cookiejar treats curl's "expires=0" (session cookie) as
# already-expired (epoch 0) and silently drops it, so a plain CookieJar
# doesn't work here. Read the value ourselves and set the header.
session_value = None
with open(cookies_file) as f:
    for line in f:
        if "echo_session" in line and not line.startswith("#\t"):
            session_value = line.rstrip("\n").split("\t")[-1]

durations_ms = []
for i in range(n):
    req = urllib.request.Request(
        f"{base_url}/feed", headers={"Cookie": f"echo_session={session_value}"}
    )
    start = time.perf_counter()
    with urllib.request.urlopen(req) as resp:
        resp.read()
    durations_ms.append((time.perf_counter() - start) * 1000)

durations_ms.sort()
p95 = durations_ms[int(len(durations_ms) * 0.95) - 1]
print(f"n={n}")
print(f"min={min(durations_ms):.2f}ms")
print(f"mean={statistics.mean(durations_ms):.2f}ms")
print(f"median={statistics.median(durations_ms):.2f}ms")
print(f"p95={p95:.2f}ms")
print(f"max={max(durations_ms):.2f}ms")
```

A short warm-up (5 requests, discarded) before each real run, to let
connection setup and any JIT-ish warm state settle:

```
python3 feed_latency.py http://localhost:8000 cookies_u_mono.txt 5    # warm, monolith
python3 feed_latency.py http://localhost:8000 cookies_u_mono.txt 100  # measured, monolith
# n=100
# min=1.57ms
# mean=2.54ms
# median=1.95ms
# p95=3.40ms
# max=38.62ms

python3 feed_latency.py http://localhost:8100 cookies_u_split.txt 5    # warm, split
python3 feed_latency.py http://localhost:8100 cookies_u_split.txt 100  # measured, split
# n=100
# min=4.74ms
# mean=6.92ms
# median=5.64ms
# p95=10.49ms
# max=45.68ms
```

The split is measurably slower on every statistic: roughly 3x on the
median (5.64ms vs 1.95ms) and roughly 3x on p95 (10.49ms vs 3.40ms). This
is the expected, teachable result, and it matches the shape of the request:
the monolith's `GET /feed` reads the precomputed timeline and hydrates the
post bodies with one in-process Postgres query, all inside a single
process and a single network hop (client -> app). The split's `GET /feed`
is client -> gateway -> feed-svc -> posts-core and back -- the gateway
proxies the request to feed-svc, and feed-svc then makes its own HTTP call
back to posts-core's internal batch-hydrate endpoint to fill in the post
body before it can respond. Two extra network hops, each with its own
connection and serialization overhead, on a request the monolith serves
with zero network hops past the client's own connection. The delta here
(roughly 2-4ms per request on loopback, on this machine) is a floor, not a
ceiling -- every hop above is localhost-to-localhost inside one Docker
network on one laptop; across real network segments (or with TLS at each
hop, or under load where the extra hop means an extra connection pool to
exhaust) the same structural gap would be larger, not smaller.

## Part 3: operational surface, monolith versus split

**Monolith, fan-out-on-write on** -- what is actually needed for a
working, precomputed, hydrated feed:

| piece | role |
|---|---|
| `app` (one process) | handles every route, including `GET /feed`; reads the Redis timeline and hydrates post bodies with one in-process Postgres query |
| `worker` (`python -m echo.worker`) | relays the outbox, fans each new post out to its author's current followers' timelines |
| `db` (Postgres) | the only datastore for users, posts, follows |
| `redis` | the fanout stream/consumer group (`queue.py`) and the precomputed timelines (`timeline.py`) |

Four pieces. (`db-replica` is not in this list: it exists for the
stage-04e read-scaling lesson, not for fan-out-on-write -- the monolith's
feed read works the same with or without it, and the Setup section above
pointed it at the primary specifically because it is not load-bearing for
this comparison.)

**Split, the full `microservices` profile**:

| piece | role | what it adds |
|---|---|---|
| `gateway` | the one public entrypoint; validates the session cookie, forwards a trusted `X-User-Id`, routes `/feed` to feed-svc and everything else to posts-core | a new deployable and a new failure point in front of every request -- if it is down, nothing is reachable at all |
| `posts-core` | the original app, minus the read-time feed join; still owns users/posts/follows and the hydrate endpoint | unchanged code, but now one dependency among several instead of the whole system |
| `posts-core-relay` | producer half of the `timeline:writes` saga: resolves an author's current followers, emits one addressed event per follower | a new background deployable with no HTTP surface of its own -- nothing to curl, only logs/metrics to watch, and a new thing that can silently fall behind or die |
| `feed-svc` | the split's read path: reads the Redis timeline, then calls posts-core's internal batch-hydrate endpoint over HTTP to fill in post bodies | the extra network hop measured in Part 2, and a new dependency (posts-core reachability) that `GET /feed` did not have before -- this is exactly why 05b's circuit breaker had to exist: posts-core being slow or down now degrades feed-svc's otherwise-independent read path |
| `feed-worker` | consumer half of the saga: applies each `{user_id, post_id}` event to the right timeline | a second new background deployable, same monitoring gap as the relay -- the two together are the saga whose consistency 05a's findings had to demonstrate explicitly, instead of getting it for free from one transaction |
| `redis` | the stream, consumer group, and timelines, now shared across posts-core, the relay, feed-svc, and the worker instead of one process's local calls | a new stateful dependency every one of the other five services needs to be up and reachable |
| `db` | still the only datastore for users/posts/follows | unchanged from the monolith |

Seven pieces, five of them new relative to the monolith's four (gateway,
posts-core-relay, feed-svc, feed-worker, and a redis that now has to be
reachable from four different services instead of one). Every one of
those five is also a reason one of the prior 05-series sub-stages had to
exist at all: 05a had to prove the saga (relay + worker + redis) actually
keeps the feed consistent instead of silently dropping fanout events; 05b
had to add a circuit breaker specifically because feed-svc's hydrate call
to posts-core is a new failure mode the monolith's in-process query never
had; 05c had to add cross-service tracing specifically because one logical
request ("get my feed") now touches three independently-deployed,
independently-logging processes instead of one.

## Reading these together

| | monolith (fan-out-on-write) | split (microservices) | delta |
|---|---|---|---|
| feed-read latency (median, n=100, warmed, loopback) | 1.95ms | 5.64ms | split ~2.9x slower |
| feed-read latency (p95, n=100, warmed, loopback) | 3.40ms | 10.49ms | split ~3.1x slower |
| deployable processes + stores for a working fanned-out feed | 4 (app, worker, db, redis) | 7 (gateway, posts-core, posts-core-relay, feed-svc, feed-worker, redis, db) | split has 3 more things to build, deploy, and keep alive |
| new failure modes introduced by the split | none (in-process call, can't partially fail) | gateway down = whole system unreachable; posts-core down = feed-svc's hydrate call fails (05b's breaker exists to degrade this gracefully); relay/worker lag = feed and graph drift apart until the saga catches up | three new ways a user-visible feed read can fail or degrade that the monolith structurally cannot have |
| what makes the split's failure modes debuggable at all | n/a -- one process, normal application logs | cross-service tracing (05c): a `traceparent` id minted at the gateway and forwarded on every outbound hop, so one external request is still followable across gateway, feed-svc, and posts-core's logs | the tracing in 05c is not a nice-to-have on top of the split; it is what makes a "did the feed read fail, and if so where" question answerable at all once the read spans three processes |

The honest read: the split is slower per feed read, needs more pieces to
run, and introduces failure modes (an unreachable gateway, a degraded
hydrate call, a lagging saga) that a single Postgres-backed process with
an in-process query cannot have by construction. None of that is free,
and none of it buys anything on *this* workload -- one process, one
Postgres, one Redis, serving a social feed at a scale where a read-time
join or a single-process fan-out is still comfortably fast. The split pays
for something this stage does not need: independent scaling and
independent deployability of the read path versus the write path, which
only matters once the two paths have different enough load or release
cadences that shipping them together is itself the bottleneck. Numbers
above are from one run on one laptop and will vary; the direction --
split slower, split with more moving parts, split with new failure modes
that needed their own sub-stages (05a's saga, 05b's breaker, 05c's
tracing) to even be manageable -- is the part that will not flip on a
different machine.

## Reproducing this

1. `docker compose up -d db`, confirm it's healthy.
2. **Monolith with fan-out-on-write:**
   ```
   docker compose -f docker-compose.yml -f docker-compose.horizontal.yml \
     -f /tmp/echo-fanout-override.yml --profile fanout \
     up -d db db-replica redis app worker
   ```
   (write the override file from the Setup section first). Sign up a
   follower and an author at `http://localhost:8000` (with the
   `Content-Type: application/json` header), follow, post, wait a few
   seconds, `GET /feed` as the follower (Part 1). Run the latency script
   against `http://localhost:8000` with the follower's cookie file (Part
   2).
3. Tear the monolith stack down before bringing up the split -- both use
   host port 8000/8100 independently but share the same `redis`/`app`
   container names under this project, so they are not meant to run at
   the same time:
   ```
   docker compose -f docker-compose.yml -f docker-compose.horizontal.yml \
     -f /tmp/echo-fanout-override.yml --profile fanout \
     down app worker redis db-replica
   ```
4. **Split:**
   ```
   docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
     build posts-core feed-svc feed-worker gateway posts-core-relay
   docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
     up -d db redis posts-core posts-core-relay feed-svc feed-worker gateway
   ```
   Same signup/login/follow/post/`GET /feed` sequence through
   `http://localhost:8100` (Part 1). Run the latency script against
   `http://localhost:8100` with the follower's cookie file (Part 2).
5. Count the services in each `docker compose ... ps` (Part 3).
6. Afterward, tear down both so no stage-05d demo leftovers affect any
   other stage's demo or the test suite:
   ```
   docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
     down posts-core posts-core-relay feed-svc feed-worker gateway redis
   docker compose -f docker-compose.yml -f docker-compose.horizontal.yml \
     -f /tmp/echo-fanout-override.yml --profile fanout \
     down app worker redis db-replica
   ```
   leaving only `db` running, same as before this stage's demo.
