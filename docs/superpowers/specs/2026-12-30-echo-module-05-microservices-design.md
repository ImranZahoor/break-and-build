# Module 5 (Microservices) design

**Spec this implements:** `docs/2026-12-07-practical-system-design-course-design.md`, Module 5 rows 5.1-5.5, read against the course anti-goals (lines 51-52: no cargo-culting, microservices-are-not-the-destination) and the back-half-depth decision (line 91: "Module 5 refactors Echo into real running services").

## Intent and the why

Teach microservices the way the rest of this course teaches: by taking the real Echo app and doing the smallest honest thing that makes the concepts concrete, then naming the tradeoff. Module 5 extracts exactly one service from the monolith, along the seam stage 4c already created (a post write that emits an event to a queue, and a timeline built from those events by a separate worker), and uses that one split to teach the whole microservices toolkit: the split itself, cross-service consistency without a shared transaction (sagas and the outbox), stopping one slow service from taking down the rest (timeouts and circuit breakers), and the plumbing services need (a gateway, service discovery, distributed tracing). The module ends (5.5) by running the monolith and the split side by side and arguing honestly whether the split paid for itself, which is why the monolith must stay intact and runnable.

The why: engineers are taught microservices as a destination and cargo-cult the decomposition before a problem demands it. This module's value is that it splits only the one piece that genuinely benefits from async decoupling (the feed fan-out), shows every microservices mechanism on that real seam, and then makes the case that a well-scaled modular monolith is often the right permanent answer. The honesty of 5.5 depends on the split being modest and the monolith being preserved for comparison.

## Goals

- Extract a real, separately deployable **Feed service** from Echo, reusing the existing domain code, and have the split topology run end to end on a laptop via a compose profile.
- Teach 5.1-5.4 each as a build-break-fix on this one seam, with a captured findings run, matching the stage-04x doc pattern (lesson doc + findings doc per sub-stage).
- Keep the monolith (stages 01-04e) byte-for-byte intact and its full test suite green, so 5.5 can run both topologies and compare.
- Build the resilience mechanisms (circuit breaker, trace propagation, discovery) by hand at teaching scale, naming the production tools (OpenTelemetry, Consul/DNS/k8s, resilience libraries) rather than depending on them.

## Non-goals

- Full decomposition. Only the Feed service is extracted. Auth, posts, social, and drops stay in the `posts-core` service. (Decomposing further was considered and rejected; see Approaches.)
- Replacing the monolith. The split is additive: new code in a `services/` directory plus a compose profile, not a migration of `src/echo`.
- Production-grade service mesh. No real service registry, no sidecars, no mTLS, no OTel collector. These are named and reasoned, not built.
- Kafka or a new broker. The split reuses the existing Redis Stream from 4c as the event transport.

## Anti-goals (a failure even if it technically works)

- Ending with a diagram-driven "microservices are the goal" message. If a learner finishes 5.5 thinking they should split their monolith, the module failed.
- Over-splitting Echo so the demo is impressive but the 5.5 argument becomes dishonest.
- Forking the domain logic so `posts-core` and `feed-svc` drift; the Feed service must reuse `src/echo` code, not copy it.
- Breaking any stage 01-04e behavior or test to make the split work.

## Constraints

- Python 3.12 (uv), FastAPI, SQLAlchemy async + asyncpg, Redis (redis.asyncio), httpx for inter-service calls, Docker Compose. No new broker, no new language.
- The monolith stays the default (`docker compose up`). The split runs under a new `microservices` compose profile. All 128 existing tests stay green, unmodified.
- Services reuse `src/echo` modules (models, db, timeline, queue, config, security) by importing them; shared domain code is not duplicated.
- Commit style and doc prose: short lowercase subjects, no Co-Authored-By, no Claude attribution, no em-dashes/en-dashes/scare quotes. Same as every prior stage.
- Each sub-stage ends on a tag and ships a PR, then a matching content slice (repo recording pack + the artifact), per the established per-stage pipeline.

## Approaches considered

- **A. Full decomposition (~3 services: Auth/Users, Posts, Drops/Feed, behind a gateway).** Rejected: a large build whose breadth mostly repeats one service's lessons, and it quietly endorses the over-decomposition that 5.5 is meant to argue against, undercutting the module's thesis.
- **B. Extract one service (Feed) along the existing 4c seam. CHOSEN.** Real running services as the spec requires, finishes a seam the code already started, teaches all of 5.1-5.4 concretely on one honest boundary, stays laptop-runnable (posts-core + feed-svc + gateway + the existing Redis/Postgres), and keeps 5.5's argument credible. Picked by the human partner.
- **C. Extract two services (Feed + Drops).** Rejected for now: a second inter-service path adds realism but noticeably more build, and Drops's lessons (a claim saga across a hypothetical inventory/payment service) largely repeat B's saga and circuit-breaker lessons. Could be a later optional extension.

## Target architecture

Three deployables under the `microservices` compose profile. External traffic enters only through the gateway.

```
client -> gateway -> posts-core   (auth, posts, social, drops; owns Postgres + the social graph)
                  -> feed-svc      (owns the timeline in Redis; serves GET /feed)

posts-core --(resolves followers, emits per-recipient timeline-write events via the 4c outbox -> Redis Stream)--> feed-svc   (async, applies writes to timelines)
feed-svc   --(synchronous bulk hydrate call: fetch post bodies by id)-->  posts-core (the seam 5.3 protects)
gateway    --(validates the session cookie against the shared session store, forwards a trusted X-User-Id)-->  both
```

- **posts-core**: the existing Echo app, unchanged in behavior. Serves `/auth`, `/posts`, `/users` (social), `/drops`. Owns the Postgres database AND the social graph. It is the producer: on `POST /posts` it writes the fan-out outbox row (4c), and the outbox relay (`relay_outbox`, run on posts-core since posts-core owns the outbox) resolves the author's current followers and emits one timeline-write event per recipient (`{user_id, post_id}`) to the Redis Stream. Recipient resolution happens here, at the producer, so feed-svc never needs the `Follow` table. Also exposes a bulk post-hydration endpoint (a new internal `POST /internal/posts:batch` taking a list of ids) for feed-svc to call.
- **feed-svc**: a new FastAPI app that owns only the per-user timeline (the existing Redis ZSET from `timeline.py`). A separate feed-worker process consumes the timeline-write events and applies them (`add_to_timeline`, already idempotent) without ever touching the social graph or Postgres. feed-svc serves `GET /feed`: reads the requester's timeline (post ids from Redis), then calls posts-core's bulk hydrate endpoint for the post content, and returns the feed. It identifies the requester from the trusted `X-User-Id` header the gateway sets.
- **gateway**: a new small FastAPI app. The single public entrypoint. Routes `GET /feed` to feed-svc and everything else to posts-core. Validates the `echo_session` cookie against the shared Redis session store and forwards a trusted `X-User-Id` header to the downstream service. Owns the service registry (discovery) and injects/propagates the trace id.

Event transport is the existing Redis Stream (4c). The event contract changes from 4c's single `post-created {post_id, author_id}` (recipients resolved by the consumer) to per-recipient `timeline-write {user_id, post_id}` (recipients resolved by the producer), so the consumer owns only its timeline store. Both services reuse `src/echo` domain modules by import, without editing them. feed-svc's timeline store and the session store are the existing Redis. The `microservices` compose profile sets `SESSION_BACKEND=redis` so a cookie minted by posts-core is visible to the gateway and feed-svc (an in-memory session store would be invisible across processes).

### Authentication across services

Sessions default to in-memory (`config.py`), which is per-process and therefore invisible to another service, so the `microservices` profile sets `SESSION_BACKEND=redis` (as the horizontal profile already does). The gateway validates the `echo_session` cookie against that shared session store and forwards a trusted `X-User-Id` header downstream; feed-svc trusts the header and uses the id directly for `read_timeline` (it does not load a `User` row). posts-core keeps validating the cookie itself for its own routes. This keeps auth logic at the edge (the gateway) and sets up 5.4's gateway as a real component rather than a dumb proxy.

## How the five topics map to build-break-fix

- **5.1 Splitting Echo into separate services.** Build: carve feed-svc and the gateway out so the happy-path feed works across two services. The "break" here is motivational rather than a failure: show what splitting costs (an extra network hop, two deployables, a feed that now depends on two services being up) against what it buys (independent scaling/deploy of the fan-out).
- **5.2 Life without a single database transaction (sagas, the outbox again).** Break: a deliberately-planted naive synchronous dual-write (this does NOT exist in the shipped code and the lesson says so) where posts-core, after committing the post, directly calls feed-svc to update the timeline; a crash or a feed-svc outage between the two leaves the post with no timeline entry (or a timeline entry for a post that rolled back). Fix: delete that synchronous call and route the existing 4c outbox across the service boundary: posts-core commits the post and its outbox row atomically, the relay resolves followers and emits timeline-write events, feed-svc applies them idempotently. The concrete demo is outbox + eventual consistency + an idempotent append-only consumer (`add_to_timeline` is a no-op on redelivery, so there is nothing to roll back). Sagas and compensating transactions are NAMED as what you would additionally need if the downstream step were not idempotent and append-only (e.g. a claim that debits inventory), rather than implied to be built here. This keeps 5.2 honest: it plants a strawman openly and teaches the real pattern Echo's seam actually needs.
- **5.3 Stopping one slow service from dragging down the rest.** Break: feed-svc's synchronous hydrate call to posts-core; when posts-core is slow or down, feed requests pile up, exhaust feed-svc's connections/workers, and the slowness cascades. Fix: a bounded timeout on the call, plus a hand-rolled circuit breaker (closed/open/half-open) that trips after repeated failures and fast-fails with a degraded fallback (serve the timeline ids with a placeholder, or a cached last-good hydrate, instead of hanging). Bulkheads and retry-with-jitter named.
- **5.4 The plumbing: finding each other, a gateway, and tracing.** Note (sequencing): 05a already stands up a minimal gateway and env-configured service URLs, because you cannot run two services without routing and addressing. So 05c's genuinely-new content is distributed tracing; the "discovery" part is largely making explicit and naming what 05a already uses (env URLs), and explaining what a real registry (DNS/Consul/k8s) adds. Break: a request that crosses gateway -> feed-svc -> posts-core has no shared identifier, so a failure or a slow hop cannot be followed across services from the logs. Fix: a trace id (W3C `traceparent`) generated at the gateway and propagated through every hop and logged at each, so one request is followable end to end; plus the gateway promoted to a first-class component and the service registry made explicit. OpenTelemetry named as the production tool.
- **5.5 Should you actually do this?** No new product code of consequence. Run both topologies (monolith via `docker compose up`, split via the profile), measure the difference (the extra hop's latency, the new failure modes, the operational surface: three deployables, two stores, a gateway), and argue the course thesis: a well-scaled modular monolith is often the right permanent answer, and this split was worth building only because the fan-out genuinely benefits from independent scaling and async decoupling. A small comparison harness and a decision rubric.

## Proposed sub-stages (each its own plan, tag, PR, content slice)

- **Stage 05a - the split and the saga (5.1 + 5.2).** New `services/` layout, feed-svc, minimal gateway routing, the `microservices` compose profile. Demonstrate the dual-write break and the outbox/queue saga fix. Tag `stage-05a-split`.
- **Stage 05b - the circuit breaker (5.3).** The feed-svc -> posts-core hydrate call, the cascade break, the timeout + circuit breaker + fallback fix. Tag `stage-05b-circuit-breaker`.
- **Stage 05c - gateway, discovery, tracing (5.4).** Promote the gateway to a first-class component, the env registry, trace-id propagation. Tag `stage-05c-plumbing`.
- **Stage 05d - the comparison (5.5).** The both-topologies comparison harness, the lesson/findings writeup, the decision rubric. Tag `stage-05d-tradeoffs`.

Each sub-stage follows the subagent-driven pipeline used for 04a-04e and ships a matching Module 5 content slice (recording pack in `docs/course/` plus the artifact section).

## What is left to the builder (plan/implementer decisions)

- Exactly how services reuse `src/echo`: import `echo.*` directly from both service entrypoints (same repo/image), without editing `src/echo`. The plan confirms the `services/` layout (e.g. `services/feed_svc/`, `services/gateway/`).
- The exact shape and route of the new bulk hydrate endpoint on posts-core (`POST /internal/posts:batch` taking a list of ids, returning the posts). It replaces, for the split, the in-process `select(Post).where(Post.id.in_(...))` the monolith feed uses; a bulk call (not N per-id calls) is what makes 5.3's cascade real.
- The timeline-write event payload and stream name, and how `relay_outbox` is extended to resolve followers and emit one event per recipient at relay time (reusing the existing `Follow` query, now on the posts-core/relay side).
- The circuit breaker's exact thresholds and state storage (in-process per feed-svc instance is fine at teaching scale; name that a shared/distributed breaker is the multi-instance production concern).
- Test strategy (decided): per-service unit tests reusing the existing fixtures where domain code is shared, PLUS one cross-service integration test wiring the three apps via `httpx` `ASGITransport` in-process (fast, CI-friendly) driving post -> event -> feed, and optionally one real-compose smoke test behind a pytest marker for the recorded findings run. The plan pins the exact fixtures.

## Decisions made during the builder check (please sanity-check these)

- **Recipient resolution at the producer** (your choice): posts-core resolves followers and emits per-recipient timeline-write events; feed-svc owns only timelines. The 4c event contract changes accordingly.
- **The outbox relay runs on posts-core** (it owns the outbox), fixing an earlier contradiction in this doc.
- **Auth:** the profile uses Redis sessions; the gateway validates the cookie and forwards a trusted `X-User-Id`; feed-svc trusts it. (See the Authentication section.)
- **5.2's dual-write is a deliberately-planted baseline**, named as such in the lesson, not presented as something Echo shipped; and the concrete fix is outbox + idempotency, with sagas/compensation named rather than built.
- **05a is the heavy sub-stage** (it carries the split, minimal gateway routing, env discovery, and the hydrate seam); 05c's new content is primarily distributed tracing.
- **Gateway is FastAPI** (not nginx), so 5.4 can show tracing and discovery in steppable code.
