# Stage 05c findings: one trace id across three services, a new id per request, a client-supplied id reused

This is the raw material for the Module 5c lesson: the split's three
services (gateway, feed-svc, posts-core) carrying one `traceparent`
trace id across every hop of a single external request, a second
request getting its own fresh id, and a client-supplied `traceparent`
surviving across all three hops instead of being overwritten. User ids,
post ids, and traceparent values below are from one real run on this
machine and are illustrative; the mechanism -- reuse an incoming trace
id if one arrived, mint one if it didn't, forward it on every outbound
call with a fresh span id, and log it at each hop -- is the reproducible
part.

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
# {"id":185,"username":"demo_u_05c"}
curl -s -X POST http://localhost:8100/auth/signup -H "Content-Type: application/json" \
  -d '{"username":"demo_a_05c","password":"secret123"}'
# {"id":186,"username":"demo_a_05c"}

curl -s -c cookies_u.txt -X POST http://localhost:8100/auth/login -H "Content-Type: application/json" \
  -d '{"username":"demo_u_05c","password":"secret123"}'
curl -s -c cookies_a.txt -X POST http://localhost:8100/auth/login -H "Content-Type: application/json" \
  -d '{"username":"demo_a_05c","password":"secret123"}'

curl -s -i -b cookies_u.txt -X POST http://localhost:8100/users/186/follow
# HTTP/1.1 204 No Content

curl -s -b cookies_a.txt -X POST http://localhost:8100/posts -F "body=hello from A, stage 05c demo"
# {"id":19,"body":"hello from A, stage 05c demo","image_url":null,"like_count":0}
```

A few seconds later, once the saga ran, `U`'s feed through the gateway
came back fully hydrated:

```
curl -s -b cookies_u.txt http://localhost:8100/feed
# [{"id":19,"author_id":186,"body":"hello from A, stage 05c demo","image_url":null}]
```

**Following one request by its trace id in the logs.** The point of
05c is that `docker compose ... logs | grep trace_id=` lets you follow a
single external request across all three services by one id. For that to
work, each service's `TraceMiddleware` INFO line has to actually reach
stdout -- and under a bare `uvicorn ... --factory` process it does not by
default: the `services.tracing` logger sits at effective level WARNING
with no handler on the root logger (uvicorn configures only its own
`uvicorn`/`uvicorn.access`/`uvicorn.error` loggers, never root), so those
INFO lines are dropped before they are written anywhere. `services/
tracing.py` closes that gap with `configure_logging()`, which attaches a
single `StreamHandler(stdout)` to the root logger at INFO (idempotently,
so the per-factory calls do not stack duplicate handlers), and each
service's app factory (`create_gateway_app`, `create_feed_app`,
`create_posts_core_app`) calls it. With that in place the grep below
produces real, correlated output.

## Part 1: one external request, one trace id across all three services

A plain `GET /feed` with no `traceparent` header, through the gateway:

```
curl -s -i -b cookies_u.txt http://localhost:8100/feed
# HTTP/1.1 200 OK
# content-type: application/json
# [{"id":19,"author_id":186,"body":"hello from A, stage 05c demo","image_url":null}]
```

A `200` with the fully hydrated post (`author_id`/`body` present, no
`degraded` key) confirms the request made it all the way from the
gateway, to feed-svc, to posts-core's internal batch-hydrate endpoint,
and back -- the same three hops `TraceMiddleware` is installed on. Now
grep the logs for the trace id that request minted at the gateway:

```
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  logs gateway feed-svc posts-core | grep trace_id=ed2b593b10c71364b63065cd6ba59e1d
# gateway-1     | 2026-12-31 12:51:47,890 INFO services.tracing GET /feed trace_id=ed2b593b10c71364b63065cd6ba59e1d service=gateway
# feed-svc-1    | 2026-12-31 12:51:47,899 INFO services.tracing GET /feed trace_id=ed2b593b10c71364b63065cd6ba59e1d service=feed-svc
# posts-core-1  | 2026-12-31 12:51:47,904 INFO services.tracing POST /internal/posts:batch trace_id=ed2b593b10c71364b63065cd6ba59e1d service=posts-core
```

One id, `ed2b593b10c71364b63065cd6ba59e1d`, in all three services, in
hop order (gateway at :890, feed-svc at :899, posts-core at :904, a few
milliseconds apart), across three different endpoints (`GET /feed` at the
edge and at feed-svc, `POST /internal/posts:batch` at posts-core). The
gateway minted the id (the request arrived with no `traceparent`),
`current_trace_id()` returned it inside the handler, and the gateway's
and feed-svc's outbound calls each forwarded it via
`propagation_header(trace_id)` -- a fresh span id each hop, the same
trace id throughout. That is one request, followable end to end by one
id.

**From the test suite**, `test_trace_id_flows_gateway_to_feed_to_posts_core`
(`tests/services/test_tracing_propagation.py`) asserts the same property
in-process, and `test_trace_line_is_emitted_at_info`
(`tests/services/test_tracing_logging.py`) asserts the line is actually
emitted at INFO with the trace id and service name in it (the very thing
the grep above depends on):

```
uv run pytest tests/services/test_tracing_propagation.py::test_trace_id_flows_gateway_to_feed_to_posts_core \
  tests/services/test_tracing_logging.py -q
# ...
# 3 passed
```

## Part 2: a second request gets a different trace id

A second, independent `GET /feed` through the gateway, grepped for its
own id:

```
curl -s -b cookies_u.txt http://localhost:8100/feed
# [{"id":19,"author_id":186,"body":"hello from A, stage 05c demo","image_url":null}]

docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  logs gateway feed-svc posts-core | grep trace_id=d3a75f4ff916b8895ad89c9b0df8fe79
# gateway-1     | 2026-12-31 12:52:00,265 INFO services.tracing GET /feed trace_id=d3a75f4ff916b8895ad89c9b0df8fe79 service=gateway
# feed-svc-1    | 2026-12-31 12:52:00,272 INFO services.tracing GET /feed trace_id=d3a75f4ff916b8895ad89c9b0df8fe79 service=feed-svc
# posts-core-1  | 2026-12-31 12:52:00,276 INFO services.tracing POST /internal/posts:batch trace_id=d3a75f4ff916b8895ad89c9b0df8fe79 service=posts-core
```

A different id, `d3a75f4ff916b8895ad89c9b0df8fe79`, again shared across
all three services -- and nothing like the first request's
`ed2b593b10c71364b63065cd6ba59e1d`. Each request with no incoming
`traceparent` runs `generate_traceparent()` fresh at the gateway (backed
by `os.urandom(16)`), so two independent requests get two independent
traces, each one followable on its own and distinct from every other
request's.

## Part 3: a client-supplied traceparent is reused across all three hops

A request with a client-chosen `traceparent` (a valid W3C header the
client picked, not one Echo minted):

```
curl -s -i -b cookies_u.txt -H "traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01" \
  http://localhost:8100/feed
# HTTP/1.1 200 OK
# [{"id":19,"author_id":186,"body":"hello from A, stage 05c demo","image_url":null}]

docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  logs gateway feed-svc posts-core | grep trace_id=4bf92f3577b34da6a3ce929d0e0e4736
# gateway-1     | 2026-12-31 12:52:03,462 INFO services.tracing GET /feed trace_id=4bf92f3577b34da6a3ce929d0e0e4736 service=gateway
# feed-svc-1    | 2026-12-31 12:52:03,464 INFO services.tracing GET /feed trace_id=4bf92f3577b34da6a3ce929d0e0e4736 service=feed-svc
# posts-core-1  | 2026-12-31 12:52:03,465 INFO services.tracing POST /internal/posts:batch trace_id=4bf92f3577b34da6a3ce929d0e0e4736 service=posts-core
```

The exact trace id the client sent, `4bf92f3577b34da6a3ce929d0e0e4736`,
is the id all three services logged -- not a freshly minted one.
`TraceMiddleware.dispatch` reuses a structurally valid incoming
`traceparent` (`parse_trace_id(incoming) or ...`) at the gateway, and
every downstream hop forwards that same id. The response is identical
whether a trace id was supplied or not; tracing is purely additive, never
part of the response contract. This is what lets a caller that already
has its own trace id (an upstream service, a load test harness, a
client-side tracer) stitch Echo's three hops into its own trace instead
of starting a disconnected one.

**From the test suite**, `test_incoming_trace_id_is_reused` proves this
against the real gateway/feed-svc/stub-posts-core wiring:

```
uv run pytest tests/services/test_tracing_propagation.py::test_incoming_trace_id_is_reused -q
# 1 passed
```

## Reading these together

| | what happened | evidence |
|---|---|---|
| one request, three services | gateway, feed-svc, and posts-core all logged the SAME trace id (`ed2b...e1d`) for one external `GET /feed` | live: `200` hydrated feed + `grep trace_id=ed2b...e1d` showing all three services. test: `test_trace_id_flows_gateway_to_feed_to_posts_core` + `test_trace_line_is_emitted_at_info` |
| a second, independent request | got its own fresh id (`d3a7...e79`), shared across the three services and different from the first | live: a second `GET /feed`, `grep` showing `d3a7...e79` in all three, unlike `ed2b...e1d` |
| a client-supplied traceparent | was reused (`4bf9...736`) across every hop instead of overwritten | live: `curl -H "traceparent: ..."`, `grep` showing the client's exact id in all three. test: `test_incoming_trace_id_is_reused` |
| discovery registry | resolves known service names, rejects unknown ones | test: `test_discovery_resolves_and_rejects` |
| no regression | x-user-id forwarding and feed ordering unchanged with tracing installed | test: `test_tracing_does_not_regress_behavior` |
| trace logs reach stdout | `configure_logging()` routes `services.tracing` INFO lines to stdout, idempotently | live: every grep above produced output. test: `test_trace_line_is_emitted_at_info` (emitted at INFO) + `test_configure_logging_is_idempotent` (one handler, not two) |

All exact ids, usernames, and container state above are from one run
on one laptop and will vary run to run; the pattern that does not vary
is the one that matters: a trace id is minted once, at the first
service to see a request, reused (not replaced) if the client already
supplied one, carried forward on every outbound call with a fresh span
id, and logged at every hop -- so the whole chain is attributable to one
request by grepping one id.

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
4. Grep the logs for the trace id that request logged:
   `docker compose -f docker-compose.yml -f docker-compose.microservices.yml
   logs gateway feed-svc posts-core | grep trace_id=` -- you will see each
   service's line; one external request's id appears in gateway, feed-svc,
   and posts-core alike. (feed-svc's healthcheck also hits `GET /feed`
   directly every few seconds and mints its own id, so filter to a
   specific `trace_id=<id>` to isolate one request.)
5. Repeat `GET /feed` a second time (Part 2) -- its grep shows a
   different id, again across all three services.
6. Repeat `GET /feed` with `-H "traceparent: 00-<32 hex>-<16 hex>-01"`
   (Part 3) -- its grep shows the supplied id reused across all three
   hops. `uv run pytest tests/services/test_tracing_propagation.py
   tests/services/test_tracing_logging.py -q` is the fast, deterministic
   in-process check of the same properties.
7. Afterward: tear the profile down and leave only the base stack
   running, so no stage-05c demo leftovers affect any other stage's demo
   or the test suite:
   ```
   docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
     down posts-core posts-core-relay feed-svc feed-worker gateway redis
   ```
