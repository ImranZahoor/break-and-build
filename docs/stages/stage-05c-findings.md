# Stage 05c findings: one trace id across three services, a new id per request, a client-supplied id reused

This is the raw material for the Module 5c lesson: the split's three
services (gateway, feed-svc, posts-core) carrying one `traceparent`
trace id across every hop of a single external request, a second
request getting its own fresh id, and a client-supplied `traceparent`
surviving across all three hops instead of being overwritten. User ids,
post ids, and traceparent values below are from one real run on this
machine and are illustrative; the mechanism -- reuse an incoming trace
id if one arrived, mint one if it didn't, and forward it on every
outbound call with a fresh span id -- is the reproducible part.

## Setup

The same `microservices` compose profile as 05a/05b, built and brought
up with `db` already running and already migrated from earlier stage
work on this branch, now with posts-core running the tracing wrapper
(`services.posts_core.app:create_posts_core_app`, Task 2's change to
`docker-compose.microservices.yml`):

```
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  build posts-core feed-svc feed-worker gateway posts-core-relay

docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  up -d db redis posts-core posts-core-relay feed-svc feed-worker gateway
```

All five came up healthy. As in 05a/05b, the gateway's signup/login
curls below need an explicit `-H "Content-Type: application/json"` --
without it curl's `-d` sends the body as
`application/x-www-form-urlencoded`, and posts-core's pydantic body
parser rejects it.

A warm feed, through the gateway (port 8100), same shape as every prior
stage's demo:

```
curl -s -X POST http://localhost:8100/auth/signup -H "Content-Type: application/json" \
  -d '{"username":"demo_u_05c","password":"secret123"}'
# {"id":183,"username":"demo_u_05c"}
curl -s -X POST http://localhost:8100/auth/signup -H "Content-Type: application/json" \
  -d '{"username":"demo_a_05c","password":"secret123"}'
# {"id":184,"username":"demo_a_05c"}

curl -s -c cookies_u.txt -X POST http://localhost:8100/auth/login -H "Content-Type: application/json" \
  -d '{"username":"demo_u_05c","password":"secret123"}'
curl -s -c cookies_a.txt -X POST http://localhost:8100/auth/login -H "Content-Type: application/json" \
  -d '{"username":"demo_a_05c","password":"secret123"}'

curl -s -i -b cookies_u.txt -X POST http://localhost:8100/users/184/follow
# HTTP/1.1 204 No Content

curl -s -b cookies_a.txt -X POST http://localhost:8100/posts -F "body=hello from A, stage 05c demo"
# {"id":18,"body":"hello from A, stage 05c demo","image_url":null,"like_count":0}
```

A few seconds later, once the saga ran, `U`'s feed through the gateway
came back fully hydrated:

```
curl -s -b cookies_u.txt http://localhost:8100/feed
# [{"id":18,"author_id":184,"body":"hello from A, stage 05c demo","image_url":null}]
```

**What ran live versus what came from the test suite, and why.** Every
HTTP interaction below -- signup, login, follow, post, and all three
`GET /feed` variants -- is real output from this live compose profile.
What is not live is the per-hop `trace_id=` log line correlation the
brief asks to grep for. Checking `docker compose ... logs gateway
feed-svc posts-core | grep trace_id=` after the warm-up and all three
demo requests returned nothing:

```
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  logs gateway feed-svc posts-core | grep trace_id=
# (no output)
```

Confirmed directly in the running gateway container that this is a
logger-configuration gap, not a buffering or timing issue --
`services/tracing.py`'s `TraceMiddleware` logs via
`logging.getLogger(__name__)` (`"services.tracing"`), and under this
profile's `uvicorn ... --factory` command none of the three services'
entrypoints ever call `logging.basicConfig` or otherwise attach a
handler to the root logger (only the standalone `python -m` worker
scripts -- `services/feed_svc/worker.py`,
`services/posts_core/relay.py` -- do that in their own `__main__`
blocks). Uvicorn's own default logging config only touches its own
`uvicorn`/`uvicorn.access`/`uvicorn.error` loggers; it never sets a
level or handler on the root logger:

```
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  exec gateway python3 -c "
import logging
logger = logging.getLogger('services.tracing')
print('effective level:', logging.getLevelName(logger.getEffectiveLevel()))
print('isEnabledFor INFO:', logger.isEnabledFor(logging.INFO))
print('root handlers:', logging.getLogger().handlers)
"
# effective level: WARNING
# isEnabledFor INFO: False
# root handlers: []
```

`services.tracing`'s effective level is `WARNING` with no handler on
root, so its `logger.info(...)` calls are filtered before they're ever
written anywhere -- `docker compose logs` has nothing to grep
regardless of how long you wait or how many requests you send. Fixing
this would mean either editing `services/tracing.py` (adding its own
`basicConfig`/handler) or editing
`docker-compose.microservices.yml`'s uvicorn commands (a `--log-config`
file); both are out of this task's scope (product code and the
already-finished compose wiring, respectively), so this is reported
honestly rather than worked around. Per Parts 1-3 below, the same trace
id behavior the logs would have shown is instead demonstrated two other
ways: the live HTTP responses (which prove the request path works
end-to-end with tracing installed, no regression), and `uv run pytest
tests/services/test_tracing_propagation.py -v`, Task 2's propagation
test, run live against the real `TraceMiddleware`/`current_trace_id`/
`propagation_header`/`discovery.resolve` code (not mocked), which
asserts exactly the same-id-across-hops and client-id-reused properties
the log grep would have shown, by having the gateway's real app, a real
feed-svc app, and a stub posts-core each record the `traceparent`
header they actually received.

## Part 1: one external request, one trace id across all three services

**Live, through the gateway:** a plain `GET /feed` with no `traceparent`
header succeeds end to end:

```
curl -s -i -b cookies_u.txt http://localhost:8100/feed
# HTTP/1.1 200 OK
# content-type: application/json
# [{"id":18,"author_id":184,"body":"hello from A, stage 05c demo","image_url":null}]
```

A `200` with the fully hydrated post (`author_id`/`body` present, no
`degraded` key) confirms the request made it all the way from the
gateway, to feed-svc, to posts-core's internal batch-hydrate endpoint,
and back -- the same three hops `TraceMiddleware` is installed on. The
log line that would show the shared trace id (`trace_id=<32 hex>
service=gateway`, then `service=feed-svc`, then `service=posts-core`,
all with the same 32-hex id) cannot be captured here for the reason
documented in Setup.

**From the test suite**, `test_trace_id_flows_gateway_to_feed_to_posts_core`
(`tests/services/test_tracing_propagation.py`) proves exactly this,
run live:

```
uv run pytest tests/services/test_tracing_propagation.py::test_trace_id_flows_gateway_to_feed_to_posts_core -v
# tests/services/test_tracing_propagation.py::test_trace_id_flows_gateway_to_feed_to_posts_core PASSED
```

The test wires up the real gateway app and the real feed-svc app (a
stub stands in for posts-core's body, recording headers only -- see the
file's docstring), sends one `GET /feed` through the gateway with no
incoming `traceparent`, and asserts that the `traceparent` the stub
feed-svc app received and the `traceparent` the stub posts-core
received both parse to the *same* 32-hex trace id. That is the one
request, one trace id, three services property, proven against the
real `TraceMiddleware.dispatch` (which mints the id at the gateway) and
the real `propagation_header()` (which gateway and feed-svc each call
before their own outbound hop, carrying the same trace id forward with
a fresh span id each time).

## Part 2: a second request gets a different trace id

**Live:** a second, independent `GET /feed` through the gateway also
succeeds:

```
curl -s -i -b cookies_u.txt http://localhost:8100/feed
# HTTP/1.1 200 OK
# [{"id":18,"author_id":184,"body":"hello from A, stage 05c demo","image_url":null}]
```

Two separate requests, two separate times `TraceMiddleware.dispatch`
ran at the gateway with no incoming `traceparent` -- each one calls
`generate_traceparent()` fresh. That function is the exact code path
exercised live here, directly:

```
uv run python3 -c "
from services.tracing import generate_traceparent, parse_trace_id
tp1 = generate_traceparent()
tp2 = generate_traceparent()
print('request 1 traceparent:', tp1, '-> trace_id', parse_trace_id(tp1))
print('request 2 traceparent:', tp2, '-> trace_id', parse_trace_id(tp2))
print('same trace id?', parse_trace_id(tp1) == parse_trace_id(tp2))
"
# request 1 traceparent: 00-7592087cc9292ab8e43b96a16191351b-d898b7d5b94c9181-01 -> trace_id 7592087cc9292ab8e43b96a16191351b
# request 2 traceparent: 00-7cd98b626815fc74daa4d149a7b816f3-d7d3b30719f71513-01 -> trace_id 7cd98b626815fc74daa4d149a7b816f3
# same trace id? False
```

Two calls, two different 32-hex trace ids -- `os.urandom(16)` backs
`_random_trace_id()`, so two independent requests through the gateway
get two independent traces, each one followable on its own, each one
distinct from every other request's trace.

## Part 3: a client-supplied traceparent is reused across all three hops

**Live:** sending a request with a client-chosen `traceparent` (a
valid W3C header the client picked, not one Echo minted) still
succeeds, and nothing about the response changes:

```
curl -s -i -b cookies_u.txt -H "traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01" \
  http://localhost:8100/feed
# HTTP/1.1 200 OK
# [{"id":18,"author_id":184,"body":"hello from A, stage 05c demo","image_url":null}]
```

The response is identical whether a trace id was supplied or not --
tracing is purely additive, never part of the response contract. What
the log line would have shown (and what the test below proves
directly) is that `4bf92f3577b34da6a3ce929d0e0e4736`, the exact trace
id the client sent in, is the trace id `TraceMiddleware.dispatch`
reuses at the gateway (via `parse_trace_id(incoming) or ...`) and the
same id every downstream hop forwards via `propagation_header(trace_id)`
-- a fresh span id each hop, the same trace id throughout.

**From the test suite**, `test_incoming_trace_id_is_reused` proves this
against the same real gateway/feed-svc/stub-posts-core wiring as Part
1, run live:

```
uv run pytest tests/services/test_tracing_propagation.py::test_incoming_trace_id_is_reused -v
# tests/services/test_tracing_propagation.py::test_incoming_trace_id_is_reused PASSED
```

It sends `GET /feed` through the gateway with a known, fixed
`traceparent` (trace id `"f" * 32`) and asserts the `traceparent` the
stub posts-core received parses to that exact same trace id -- not a
freshly minted one. The full suite run (below) also confirms
`test_discovery_resolves_and_rejects` (the env-backed registry resolves
`"posts-core"`/`"feed-svc"` and raises on an unknown name) and
`test_tracing_does_not_regress_behavior` (the same x-user-id forwarding
and feed ordering 05a/05b already relied on, unchanged once tracing is
installed):

```
uv run pytest tests/services/test_tracing_propagation.py -v
# tests/services/test_tracing_propagation.py::test_trace_id_flows_gateway_to_feed_to_posts_core PASSED
# tests/services/test_tracing_propagation.py::test_incoming_trace_id_is_reused PASSED
# tests/services/test_tracing_propagation.py::test_discovery_resolves_and_rejects PASSED
# tests/services/test_tracing_propagation.py::test_tracing_does_not_regress_behavior PASSED
# 4 passed in 0.68s
```

## Reading these together

| | what happened | evidence |
|---|---|---|
| one request, three services | gateway, feed-svc, and posts-core all see the same trace id for one external `GET /feed` | live: `200`, fully hydrated feed. test: `test_trace_id_flows_gateway_to_feed_to_posts_core` PASSED -- stub feed-svc and stub posts-core both recorded the same trace id |
| a second, independent request | gets its own fresh trace id, different from the first | live: a second `GET /feed`, `200`, same response shape. direct: two live `generate_traceparent()` calls produced two different 32-hex ids |
| a client-supplied traceparent | is reused across every hop instead of being overwritten | live: `curl -H "traceparent: ..."` through the gateway, `200`, unaffected response. test: `test_incoming_trace_id_is_reused` PASSED -- posts-core's stub received the exact client-supplied trace id |
| discovery registry | resolves known service names, rejects unknown ones | test: `test_discovery_resolves_and_rejects` PASSED |
| no regression | x-user-id forwarding and feed ordering unchanged with tracing installed | test: `test_tracing_does_not_regress_behavior` PASSED |
| log-line grep (`trace_id=` across all three services) | could not be captured in this environment | live: empty grep; confirmed via direct inspection that `services.tracing`'s logger has effective level `WARNING` and the root logger has no handler under this profile's uvicorn commands -- a logging-configuration gap outside this task's scope to fix (would require editing `services/tracing.py` or the compose file's uvicorn commands) |

All exact ids, usernames, and container state above are from one run
on one laptop and will vary run to run; the pattern that does not vary
is the one that matters: a trace id is minted once, at the first
service to see a request, reused (not replaced) if the client already
supplied one, and carried forward on every outbound call with a fresh
span id so the whole chain is attributable to one request -- whether
or not this particular environment's logging configuration surfaces
that id in `docker compose logs`.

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
   Setup), follow, and post. `GET /feed` as the follower to see the
   hydrated post (Part 1).
4. Repeat `GET /feed` a second time (Part 2) -- the response is
   identical in shape; the trace id each request's `TraceMiddleware`
   minted underneath is different, as the direct `generate_traceparent()`
   calls in Part 2 show.
5. Repeat `GET /feed` with `-H "traceparent: 00-<32 hex>-<16 hex>-01"`
   (Part 3) -- the response is unaffected; the supplied trace id is the
   one reused across hops, as `test_incoming_trace_id_is_reused` shows.
6. Try `docker compose -f docker-compose.yml -f docker-compose.microservices.yml
   logs gateway feed-svc posts-core | grep trace_id=` -- expect no
   output in this environment, for the logging-configuration reason
   documented in Setup; `uv run pytest
   tests/services/test_tracing_propagation.py -v` is the reproducible
   substitute (`4 passed`, fast, deterministic, no real posts-core
   needed).
7. Afterward: tear the profile down and leave only the base stack
   running, so no stage-05c demo leftovers affect any other stage's demo
   or the test suite:
   ```
   docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
     down posts-core posts-core-relay feed-svc feed-worker gateway redis
   ```
