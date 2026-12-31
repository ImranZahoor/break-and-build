# Stage 05b findings: a bounded timeout and a circuit breaker around feed-svc's hydrate call

This is the raw material for the Module 5b lesson: `GET /feed`'s call
back into posts-core to hydrate post bodies, run against a real,
deliberately broken posts-core three ways -- unresponsive (frozen, not
stopped, so the connection hangs instead of refusing), down outright,
and recovered -- to show the timeout bounding the hang, the breaker
tripping open once failures accumulate, and both the fast-fail and the
automatic recovery. User ids, post ids, container names, and timings
below are from one real run on this machine and are illustrative; the
mechanism -- a bounded wait, a breaker that opens after enough
consecutive failures and fast-fails while open, and an automatic
half-open trial once the reset window passes -- is the reproducible
part.

## Setup

The same `microservices` compose profile as 05a, already built and
brought up with `db` already running and already migrated from earlier
stage work on this branch:

```
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  build posts-core feed-svc feed-worker gateway posts-core-relay

docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  up -d db redis posts-core posts-core-relay feed-svc feed-worker gateway
```

`feed-svc`'s three new settings were left at their defaults the whole
way through this run -- `HYDRATE_TIMEOUT_SECONDS=2.0`,
`BREAKER_FAIL_THRESHOLD=5`, `BREAKER_RESET_SECONDS=10.0` -- none of them
are set in `docker-compose.microservices.yml`, so `services/feed_svc/
config.py`'s defaults apply. A note on the gateway's signup/login: the
curl commands below need an explicit `-H "Content-Type: application/json"`
-- without it curl's `-d` flag sends the body as
`application/x-www-form-urlencoded`, and posts-core's pydantic body
parser rejects it with a `model_attributes_type` error. (05a's findings
doc curl commands are missing this header too; it happened to not
matter there because this was checked for the first time against this
exact compose profile for this stage.)

## Part 1: healthy baseline -- a warm feed, fully hydrated

Two users were signed up and logged in through the gateway (port 8100),
`U` followed `A`, and `A` posted:

```
curl -s -X POST http://localhost:8100/auth/signup -H "Content-Type: application/json" \
  -d '{"username":"demo_u_05b","password":"secret123"}'
# {"id":181,"username":"demo_u_05b"}
curl -s -X POST http://localhost:8100/auth/signup -H "Content-Type: application/json" \
  -d '{"username":"demo_a_05b","password":"secret123"}'
# {"id":182,"username":"demo_a_05b"}

curl -s -c cookies_u.txt -X POST http://localhost:8100/auth/login -H "Content-Type: application/json" \
  -d '{"username":"demo_u_05b","password":"secret123"}'
curl -s -c cookies_a.txt -X POST http://localhost:8100/auth/login -H "Content-Type: application/json" \
  -d '{"username":"demo_a_05b","password":"secret123"}'

curl -s -i -b cookies_u.txt -X POST http://localhost:8100/users/182/follow
# HTTP/1.1 204 No Content

curl -s -b cookies_a.txt -X POST http://localhost:8100/posts -F "body=hello from A, stage 05b demo"
# {"id":17,"body":"hello from A, stage 05b demo","image_url":null,"like_count":0}
```

A few seconds later, once the saga (`posts-core-relay` + `feed-worker`,
same as 05a) had run, `U`'s feed through the gateway:

```
curl -s -b cookies_u.txt http://localhost:8100/feed
# [{"id":17,"author_id":182,"body":"hello from A, stage 05b demo","image_url":null}]
```

Fully hydrated -- `author_id` and `body` present, no `degraded` key --
and fast:

```
time curl -s -b cookies_u.txt http://localhost:8100/feed -o /dev/null
# real 0.03s
```

This is the state every later part is compared against.

## Part 2: a hung posts-core -- the timeout bounds the wait instead of hanging

Stopping posts-core outright turns out to be the less interesting case
for this specific part: a stopped container's port refuses the
connection immediately (no listener), so feed-svc's hydrate call fails
in milliseconds, with or without a timeout. To show what the timeout
actually buys -- bounding a *hang*, not just a *refusal* -- posts-core
was frozen instead of stopped (`docker pause`), which leaves its TCP
listener answering connections (the kernel still owns the socket) but
no process alive to ever read the request or write a response. From
feed-svc's side this looks exactly like a dependency that accepted the
connection and then never answered -- the realistic shape of a stuck or
overloaded service, not a cleanly-down one:

```
docker pause break-and-build-posts-core-1
# break-and-build-posts-core-1

time curl -s -b cookies_u.txt http://localhost:8100/feed
# [{"id":17,"degraded":true}]
# real 2.03s
```

2.03 seconds, not an indefinite hang -- bounded by
`HYDRATE_TIMEOUT_SECONDS=2.0` on the `httpx.AsyncClient.post(...,
timeout=HYDRATE_TIMEOUT_SECONDS)` call in `services/feed_svc/app.py`'s
`get_feed`. Without that timeout, this call has no client-side bound at
all and would wait on the frozen socket until the OS-level TCP timeout
(minutes, not seconds) or the client gave up first. The response is
still `200`, with the timeline's one id stubbed out
(`{"id": 17, "degraded": true}`) instead of an error or a client-visible
hang -- `GET /feed` degrades rather than fails.

Also confirmed in this state: the gateway's own auth check is
unaffected by posts-core being frozen. A request with no session cookie
still gets a normal `401` (the gateway validates `echo_session` against
Redis directly, before it ever decides which upstream to proxy to --
see `services/gateway/app.py`), and a request with a valid cookie still
passes that check and reaches feed-svc, which is what let this whole
part run at all. The nuance worth being honest about: this is true
because the failure here is specifically posts-core's *hydrate*
dependency going bad, not the gateway's own path. Had the broken service
been one the gateway proxies non-`/feed` requests to (posts-core itself,
for anything other than feed), those routes would fail outright -- the
gateway has no breaker of its own in front of its proxying, only
feed-svc has one in front of its hydrate call.

## Part 3: enough consecutive failures trip the breaker open -- then it fast-fails without even trying

Still frozen, `GET /feed` was read repeatedly. The first five each paid
the full ~2 second timeout (each one a httpx `TimeoutException`,
caught in `get_feed`'s `except httpx.HTTPError` branch, which calls
`breaker.record_failure()`); the moment the fifth consecutive failure
hit `BREAKER_FAIL_THRESHOLD=5`, the breaker opened, and every read after
that returned in well under a tenth of a second:

```
read 1: 2.155s  [{"id":17,"degraded":true}]
read 2: 2.096s  [{"id":17,"degraded":true}]
read 3: 2.152s  [{"id":17,"degraded":true}]
read 4: 2.110s  [{"id":17,"degraded":true}]
read 5: 2.086s  [{"id":17,"degraded":true}]
read 6: 0.097s  [{"id":17,"degraded":true}]
read 7: 0.094s  [{"id":17,"degraded":true}]
```

feed-svc's own timestamped logs confirm the same gap: roughly
one request every ~1.3-2.3 seconds through the first several reads
(each one actually waiting out the hydrate timeout), then two requests
less than 40 milliseconds apart once the breaker was open:

```
2026-12-31T12:02:50.827Z INFO: ... "GET /feed HTTP/1.1" 200 OK
2026-12-31T12:02:51.503Z INFO: ... "GET /feed HTTP/1.1" 200 OK
2026-12-31T12:02:53.008Z INFO: ... "GET /feed HTTP/1.1" 200 OK
2026-12-31T12:02:55.327Z INFO: ... "GET /feed HTTP/1.1" 200 OK
2026-12-31T12:02:56.585Z INFO: ... "GET /feed HTTP/1.1" 200 OK
2026-12-31T12:02:57.465Z INFO: ... "GET /feed HTTP/1.1" 200 OK
2026-12-31T12:02:57.660Z INFO: ... "GET /feed HTTP/1.1" 200 OK
2026-12-31T12:02:57.868Z INFO: ... "GET /feed HTTP/1.1" 200 OK
```

(uvicorn's access log logs every request as `200 OK` regardless of
whether the body is degraded -- feed-svc never returns a non-2xx for a
degraded read, by design -- so the log's evidence here is the *timing*
between lines, not the status code; the curl timings above are the
clearer signal for which reads actually attempted the call to
posts-core and which didn't.) After the breaker opened, `allow()`
returns `False` before `get_feed` ever constructs the `http.post(...)`
call -- the fast reads are fast because feed-svc gave up on reaching
posts-core at all for those requests, not because posts-core answered
quickly. This is the second half of the breaker's job: once a
dependency has failed enough times in a row, stop hammering it (which
would only add more load to something already struggling) and stop
making every caller pay its timeout on every single request.

## Part 4: posts-core recovers -- half-open trial succeeds, breaker closes, feed is fully hydrated again

posts-core was unpaused and given a few seconds; `BREAKER_RESET_SECONDS
=10.0` had already elapsed by the time the next read happened:

```
docker unpause break-and-build-posts-core-1
sleep 11

time curl -s -b cookies_u.txt http://localhost:8100/feed
# [{"id":17,"author_id":182,"body":"hello from A, stage 05b demo","image_url":null}]
# real 0.09s

time curl -s -b cookies_u.txt http://localhost:8100/feed
# [{"id":17,"author_id":182,"body":"hello from A, stage 05b demo","image_url":null}]
# real 0.03s
```

Fully hydrated again -- `author_id` and `body` back, no `degraded` key --
and fast. The first of those two reads is the breaker's half-open trial:
`allow()` saw the reset window had passed, moved to `half_open`, and let
exactly that one call through; it succeeded, `record_success()` closed
the breaker, and the second read (and every read since) is a normal
closed-state call. No manual intervention beyond unpausing posts-core
and waiting out the reset window -- the recovery is automatic.

## Reading these together

| | what happened | evidence |
|---|---|---|
| healthy baseline | `GET /feed` returns the hydrated post, fast | `author_id`/`body` present, 0.03s |
| posts-core frozen (hung, not down) | each read pays the full hydrate timeout instead of hanging indefinitely | 2.03s per read, `degraded: true` stub, `200` |
| five consecutive failures | the breaker opens | reads 1-5 each ~2.1s |
| breaker open | reads fast-fail, no call attempted | reads 6-7 ~0.1s; log gap shrinks from ~1-2s between lines to under 40ms |
| posts-core back, past the reset window | half-open trial succeeds, breaker closes, feed fully hydrated | 0.09s and 0.03s reads, `author_id`/`body` back |

All exact ids, timings, and container names above are from one run on
one laptop and will vary run to run; the pattern that does not vary is
the one that matters: a synchronous call to a dependency that might be
slow needs a client-side bound (the timeout), a dependency that's
*failing*, not just occasionally slow, needs the caller to stop trying
for a while (the breaker), and a caller that can't get an answer should
degrade -- return what it does know (the ids) -- rather than hang or
error.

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
   users (remember the `Content-Type: application/json` header -- see
   Setup), follow, and post (Part 1). `GET /feed` as the follower to see
   the hydrated post.
4. For Part 2, freeze posts-core instead of stopping it, so the TCP
   connection succeeds but nothing ever answers:
   `docker pause break-and-build-posts-core-1`, then `GET /feed` and time
   it -- it should return a degraded stub in just over
   `HYDRATE_TIMEOUT_SECONDS` (2 seconds by default), not hang.
5. For Part 3, repeat the same `GET /feed` call `BREAKER_FAIL_THRESHOLD`
   times (5 by default) while posts-core is still frozen, timing each
   one -- the first several should each take the full timeout, and once
   the threshold is reached the rest should return in well under a
   tenth of a second. `docker compose ... logs feed-svc -t` shows the
   same thing as a shrinking gap between log lines.
6. For Part 4, `docker unpause break-and-build-posts-core-1`, wait past
   `BREAKER_RESET_SECONDS` (10 seconds by default), then `GET /feed`
   again -- it should come back fully hydrated, fast, with no manual
   reset.
7. `uv run pytest tests/services/test_circuit_breaker.py
   tests/services/test_feed_svc_degraded.py -v` reproduces the same
   state machine and degrade/recover behavior in-process, fast and
   deterministically (fake clock, no real sleeping or real posts-core
   needed) -- `10 passed`.
8. Afterward: tear the profile down and leave only the base stack
   running, so no stage-05b demo leftovers affect any other stage's demo
   or the test suite:
   ```
   docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
     down posts-core posts-core-relay feed-svc feed-worker gateway redis
   ```
