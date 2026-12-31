# Stage 05c: finding each other, a single entrypoint, and a trace id that survives the trip

05a split Echo into three deployables (posts-core, feed-svc, gateway)
and 05b put a timeout and a breaker around the one new cross-service
call. Neither stage asked two more basic questions a real split raises
immediately: how does a client find the right service to call in the
first place, and once a request has crossed two or three services, how
do you even tell which log lines across which processes belong to the
same request? This stage answers both -- a single public entrypoint plus
a tiny name-to-URL registry for "where is X," and a trace id that rides
along on every hop and gets logged everywhere it goes.

## Why a client needs one entrypoint, not a URL for every service

Before 05a, a client called one process: the monolith, one base URL,
every route. After 05a, Echo is three processes. If every client had to
know that `/feed` lives on feed-svc, `/posts` lives on posts-core, and
whatever comes after this split lives on a fourth URL -- the client
would need to track the service topology itself, and every time a
service moved, split again, or got a new address, every client would
need to change too. That coupling -- callers hardcoding where things
live -- is exactly what made the stage-01 monolith easy to call and is
exactly what a split should not reproduce at the client's expense.

The gateway (`services/gateway/app.py::create_gateway_app`) is Echo's
answer: one public URL (port 8100 in the microservices profile), one
thing a client needs to know. Internally it does know the topology --
`/feed` (and anything under it) goes to feed-svc, everything else goes
to posts-core (`_target_base_url`) -- but that knowledge lives in
exactly one place, behind exactly one door, and every client-facing
concern (the `echo_session` cookie, the trusted `X-User-Id` header) is
validated and attached once, at the gateway, rather than re-implemented
by every service that might need to trust a caller's identity. A client
that only ever talks to one address doesn't need to change when the
services behind that address are added, removed, or rearranged.

## What service discovery is, and the spectrum from here to production

Once something *inside* the system needs to find another service --
the gateway needs feed-svc's and posts-core's addresses, feed-svc needs
posts-core's -- that's service discovery: answering "where is service
X right now" without the caller hardcoding the answer. Echo's version
(`services/discovery.py::resolve`) is the smallest thing that counts as
discovery rather than hardcoding: a dict built once from two
environment variables (`POSTS_CORE_URL`, `FEED_SVC_URL`), with
`resolve("posts-core")` and `resolve("feed-svc")` as the one place
other code asks "where is X" instead of importing the URL constant
directly, and a `ValueError` for any name not in the registry. In this
stage the gateway is what routes through `resolve()`, since it is the one
service that fans out to both upstreams; feed-svc has a single upstream
(posts-core, for hydration) and still reads it from its own config, so
only the gateway is wired through the registry so far. Routing every
inter-service lookup through one registry is the natural next step.

That's one end of a real spectrum:

- **A hardcoded env registry** (what's built here): a fixed dict, read
  once at process start, mapping a small number of known names to URLs
  pulled from the environment. Works fine for a handful of services
  that don't change address while running, which is exactly compose's
  model -- each service gets a stable DNS name on the compose network
  for its whole lifetime.
- **DNS-based discovery** (a Kubernetes headless Service, a plain SRV
  record): the same "ask a name, get an address" shape, but backed by
  something that actually tracks which instances are alive right now,
  so a name resolves to whichever replicas are currently up, not a
  value fixed at your own process's startup.
- **A dedicated registry** (Consul, etcd, a service mesh's control
  plane): services register themselves on startup and deregister (or
  get evicted) on failure; callers get live membership, often with
  health-aware routing, load balancing across instances, and failure
  detection built in -- the things a fixed env var can never provide
  because it was never looking.

The difference that matters: Echo's registry is read once, assumes
whatever `resolve()` returns is reachable, and has no notion of "this
instance died, route elsewhere." A real discovery system's whole job is
answering that last part continuously. For two or three services on a
single compose network, a fixed name is enough; for a fleet where
instances come and go, it isn't, and that's precisely the gap DNS/
Consul/k8s-style discovery close.

## Why a request that crosses services is nearly impossible to debug without a shared id

In the monolith, "what happened for this request" was one process's
logs, in request order. After the split, one `GET /feed` is at minimum
three processes' worth of logs: the gateway's, feed-svc's, and
posts-core's. Each service handles many requests from many clients,
interleaved, with no inherent marker saying which lines across which
services belong to the same external call. Staring at three separate
log streams and trying to match them up by timestamp alone falls apart
under any real concurrency -- two requests to the same endpoint a few
milliseconds apart produce lines that overlap, and there's nothing in
an unmarked log line that says "I'm part of the same story as that
line over there, in that other process."

A trace id fixes this by being the one piece of data every hop agrees
to carry and log: the gateway logs it, feed-svc logs it, posts-core
logs it, all with the identical value, for the lines that belong to the
same external request. Once that's true, debugging a single request's
path across services stops being "correlate by eye" and becomes "grep
one id, see the whole path" -- every log line from every service that
has anything to do with this request, in order, regardless of which
process wrote it.

## Trace versus span, at a glance

Two words that sound similar and mean different things:

- **Trace id**: one value, assigned once (by the first service to see
  the request -- here, the gateway, or reused from an incoming
  `traceparent` if the client already supplied one), carried unchanged
  across every hop of that request's entire journey. It answers "which
  request is this."
- **Span**: one hop's worth of work. Each service that handles the
  request, or makes an outbound call as part of handling it, gets its
  own span id (`_random_span_id()`, fresh every time
  `propagation_header()` builds an outbound header). It answers "which
  specific leg of the journey is this."

Concretely: one `GET /feed` through the gateway has one trace id and at
least two spans -- the gateway's own handling of the inbound request,
and the span it mints when it calls feed-svc; feed-svc's handling is
itself a span, and the span it mints when it calls posts-core is
another. `services/tracing.py`'s `TraceMiddleware` handles the trace id
half (reuse incoming, mint if absent, make it available via
`current_trace_id()`); `propagation_header(trace_id)` handles the span
half (same trace id, fresh span id, every outbound hop). A full tracing
system (see Known limits) turns each span into a structured record with
its own start/end time, so a trace isn't just "one id in everyone's
logs" but a navigable tree of exactly how long each hop took and where
in the chain time was spent; this stage builds the id that makes a
request followable, not that tree.

## Decision rules

- **Give clients one public entrypoint, not a URL per service.** A
  client should need to know one address; which services exist behind
  it, and how many, is an implementation detail the gateway owns and
  can change without every caller changing too.
- **Resolve services by name, not by hardcoded URL.** Even the smallest
  version of this -- an env-backed dict behind one `resolve()` function
  -- means a service's address lives in exactly one place, not
  scattered across every caller that happens to need it.
- **Propagate a trace id through every hop, and log it at every hop.**
  An id that's minted but never forwarded, or forwarded but never
  logged, buys nothing -- the whole value is being able to grep one id
  and see a single request's entire path across every service it
  touched.

## Known limits

This is a hand-rolled, single-header trace, not full distributed
tracing. What's built here is one piece of data (a 32-hex trace id
inside a W3C-shaped `traceparent` string) threaded through a
contextvar and forwarded on outbound calls -- there is no span
hierarchy recorded anywhere (each hop mints a fresh span id, but
nothing stores which span is whose child, how long any span took, or
how the spans nest into a tree), no sampling (every single request is
fully traced, which is fine at this scale and would be a real cost
decision at production volume), no collector to receive and store
spans centrally, and no visualization UI to browse a request's path
instead of grepping log lines by hand. OpenTelemetry's actual context
propagation (the real standard this borrows its header shape from),
real span objects with timing and parent/child relationships, exporters
that ship spans to a backend, and a UI like Jaeger or Tempo to browse a
trace visually are the production step past this; none of them are
built here.

The discovery registry (`services/discovery.py`) is a fixed dict read
once from two environment variables, not a real discovery system --
it has no notion of multiple instances behind one name, no health
checking, and no way to learn that an address changed without a
process restart. DNS-based discovery, Consul, etcd, or a service mesh
are the real versions this stands in for; see "What service discovery
is" above for the spectrum.

There is no central log aggregation in this stage -- "grep each
service's docker compose logs for the trace id" is the entire
correlation mechanism, and (see `stage-05c-findings.md`'s Setup) it
depends on each service's logger actually being configured to emit
those lines, which this profile's bare `uvicorn --factory` commands
don't do by default. A log aggregator (anything that ships every
service's logs to one searchable place -- an ELK/Loki stack, a hosted
log service) or a real tracing backend (Jaeger, Tempo, any
OpenTelemetry-compatible collector with a UI) is what "grep one id
across however many services" becomes in production -- one query
against one index, instead of one `grep` per service's log stream, and
with none of this stage's dependency on each process having an INFO
handler configured.
