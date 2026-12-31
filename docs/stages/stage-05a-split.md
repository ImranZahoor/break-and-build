# Stage 05a: splitting Feed out of the monolith

Every stage through 04e scaled the monolith -- more connections, a
replica, a cache, a queue, a lock, a shard -- but it stayed one
deployable talking to one (or one sharded) database. This stage is the
first one that actually draws a service boundary: Feed becomes its own
process, with its own store, reachable only over HTTP, and a gateway
becomes the single public entrypoint in front of both it and the
original app (now called posts-core). This is the point in the course
where "scale the monolith" stops being the answer and "split it" starts
being one -- and the stage is built to be honest about what that split
costs, not just what it buys.

## What actually moved, and what didn't

Four pieces were pulled out, on purpose, because the split only teaches
something if it's a boundary that actually decomposes the system's
coupling, not an arbitrary line drawn through it:

- **feed-svc** (`services/feed_svc/app.py`) owns the per-user timeline --
  a Redis sorted set -- and serves `GET /feed` only. It never touches
  Postgres and never imports `Follow`. It hydrates post bodies by calling
  posts-core's `POST /internal/posts:batch` over HTTP -- the one contract
  the two services share.
- **The saga producer** (`services/posts_core/relay.py::relay_fanout`)
  stays on posts-core's side specifically because posts-core is the one
  service that still owns the social graph. It resolves "who should see
  this post" -- the author's *current* followers -- before publishing
  anything, and emits one already-addressed `{user_id, post_id}` event
  per follower onto a new stream (`timeline:writes`,
  `services/common.py`).
- **The saga consumer** (`services/feed_svc/worker.py::
  apply_timeline_write`) is deliberately dumb: given `{user_id,
  post_id}`, it does one thing -- append to that user's Redis timeline.
  It never resolves recipients itself, which is what keeps feed-svc
  graph-free. This producer-resolves-recipients split is the load-bearing
  decision here: the alternative (publish the raw post/author event and
  let the consumer resolve followers) would force feed-svc to either call
  back into posts-core for the follower list on every event, or keep its
  own copy of the social graph -- both reintroduce exactly the coupling
  the split is trying to remove.
- **The gateway** (`services/gateway/app.py`) is the only public
  surface. It validates the `echo_session` cookie against the
  Redis-backed session store (shared with posts-core's own login/signup
  via `SESSION_BACKEND=redis`) and forwards a trusted `X-User-Id` header
  -- stripping any client-supplied one first, so a client can never
  spoof another user's identity just by setting the header itself. It
  routes `/feed` to feed-svc and everything else to posts-core.

Everything else -- `Follow`, auth, likes, drops, the monolith's own
original fan-out worker (`src/echo/worker.py`, 4c's) -- stayed exactly
where it was. `GET /posts/{id}`, cross-shard concerns, and the follow
graph itself are not this stage's problem; see Known limits.

## What the split costs

Splitting one request into two services doesn't just add a network hop
-- it removes a guarantee that used to be free. In the monolith, `POST
/posts` writing the post row and writing the Outbox row happened in the
*same Postgres transaction*: either both committed or neither did. Once
feed-svc has its own store (Redis, not even the same database
technology), there is no transaction that can span both. The post commit
and the timeline write are now two separate operations in two separate
systems, and the gap between them is real, observable time -- the
integration test (`tests/services/test_split_integration.py`) asserts
this directly: `GET /feed` returns empty immediately after the post,
and only returns the post once the saga has actually run.

That gap is also why every request about "the feed" now costs an extra
hop: feed-svc doesn't have post bodies, so `GET /feed` always makes a
second call (`POST /internal/posts:batch`) back into posts-core to
hydrate. The monolith's `GET /feed` was one join; the split's is one
Redis read plus one HTTP round trip. That's the price of the boundary --
paid on every read, not just the ones where something goes wrong.

And there are now two things to deploy, version, and keep healthy
instead of one -- two codebases to reason about independently (even
though, here, they live in one repo), two sets of logs, two things that
can be "up" or "down" independently of each other. Stage-05a's planted
break (see the findings doc's Part 2) is deliberately about exactly this:
once there are two services, "is the other one up right now" becomes a
real, recurring question that a single-process monolith never had to
ask.

## The dual-write problem, and the planted break that demonstrates it

The findings doc's Part 2 is a deliberately planted baseline, not real
code: it imagines a naive version of this split where posts-core, on
every `POST /posts`, called feed-svc directly and synchronously to push
the timeline write -- no queue, no record, just an RPC in the request
path. When feed-svc is unreachable, that call fails, the post is still
committed (it already was, in its own transaction), and the timeline
write is lost -- permanently, because there is nothing anywhere that
remembers it was ever supposed to happen. This is the dual-write
problem in its purest form: two systems that need to agree, written to
independently, with no mechanism forcing them to agree if either write
fails.

The real split (Task 3's work, exercised live in the findings doc's Part
3) does not have this flaw, and the fix is the same device 4c's monolith
worker already used for its own fan-out: the outbox. `POST /posts`
writes an `Outbox` row in the *same* Postgres transaction as the post
itself -- so the post and "there is pending fan-out work for this post"
either both commit or neither does, same as before the split. What's
new in 05a is what happens on the other side of that outbox: instead of
the monolith's single worker resolving followers and fanning out
in one process, `relay_fanout` (the producer, on posts-core's side,
where the social graph lives) resolves followers and publishes one
already-addressed event per follower onto `timeline:writes`, and
`feed-worker` (the consumer, on feed-svc's side, graph-free) applies
each one. If feed-worker is down, the events pile up, unacked, on the
stream -- durable, not lost -- and get applied once it's back. If
posts-core-relay itself dies mid-batch, the affected Outbox rows are
still unsent, and the next pass republishes them -- a harmless
duplicate, not a lost write, because `apply_timeline_write`'s
Redis ZADD is idempotent on a repeat `(user_id, post_id)` pair.

## Eventual consistency, idempotency, and the saga that wasn't built

This is an eventually consistent system now, in a way the monolith
never was: there is a real window -- milliseconds in practice, but
unbounded in principle if posts-core-relay or feed-worker are down for a
while -- during which the post exists and the feed hasn't caught up yet.
Every consumer of this system has to be able to tolerate that window;
"the feed is always fresh" was true in the monolith by construction and
is not true here.

The at-least-once delivery that makes the outbox durable also means
redelivery is a real possibility, which is why `apply_timeline_write`
being idempotent (the same `(user_id, post_id)` ZADD member/score pair,
applied twice, has the same end state as applied once) is not optional
-- it's the other half of what makes publish-then-mark safe. The two
properties (durable record of pending work, idempotent application of
that work when it's redelivered) are what jointly make this saga
recoverable from either side crashing at almost any point.

**What this is not** is a saga with compensation, and that's worth
naming rather than leaving implicit: sagas in the distributed-transaction
sense exist because some multi-step workflows need to *undo* earlier
steps when a later one fails (refund a payment because the shipment
step failed, release a reserved seat because checkout failed). This
flow has no such step -- a user's timeline is an append-only log of post
ids, and there's nothing to compensate; a timeline write either hasn't
happened yet or has, and "apply it late" is always a valid outcome, never
one requiring rollback of something else. The producer/consumer
relay-and-apply pattern here is deliberately the simpler case: durable
at-least-once delivery plus idempotent application, not full saga
orchestration with compensating transactions. If a future stage added a
step that could need undoing (charging money for a promoted post, say),
that would be the point to reach for real saga/compensation machinery;
this stage doesn't need it and doesn't pretend to.

## Decision rules

- **Split a service out when it has a genuinely different scaling or
  ownership shape, not just because "microservices."** Feed earns its
  own service here because it's a fundamentally different data shape (a
  Redis sorted set, not a relational join) with a fundamentally different
  owner question (feed-svc never needs to know about `Follow`) -- not
  because splitting is inherently better than not splitting.

- **Decide where recipient resolution happens before writing the saga,
  and put it with whoever owns the data it needs.** Producer-resolves
  (posts-core, which owns `Follow`) was the right call here specifically
  because the alternative forces the graph-free side to either call back
  for it or duplicate it. This is a case-by-case call, not a universal
  rule -- a different boundary might make consumer-resolves the right
  shape instead.

- **Once a write crosses a service (and store) boundary, assume the two
  sides can disagree, and build the outbox-equivalent before shipping
  the happy path.** A synchronous cross-service call with no durable
  record of "this still needs to happen" is a dual-write bug waiting for
  an outage, not a simplification.

- **Match delivery semantics to idempotency, not the other way around.**
  At-least-once delivery (the realistic choice for a durable queue/stream)
  requires the consumer's apply step to be idempotent; building the
  apply step first and bolting on delivery guarantees later tends to
  produce double-applied writes instead.

- **Don't build saga compensation for a workflow that has nothing to
  compensate.** An append-only log (a timeline, an audit trail, most
  event-sourced state) only ever needs "apply once, eventually, possibly
  more than once" -- not a multi-step rollback protocol. Reach for real
  compensation only once a step genuinely has a side effect that must be
  undone if a later step fails.

## Known limits

The social graph (`Follow`), auth, and the Drops feature are not split
out -- they stay on posts-core, as before this stage. Splitting *a*
service out doesn't require splitting every service out, and this stage
deliberately draws exactly one boundary to keep the lesson about the
boundary itself legible, not about redesigning the whole system at once.

`GET /posts/{id}` was not moved or touched; it's still posts-core's own
route, serving a single post by id the same way it always has. Any
cross-shard concerns from 4e are independent of this split and out of
scope here -- 05a doesn't combine with sharding.

The gateway trusts whatever numeric string it resolves from the session
store and forwards it as `X-User-Id` without further validation on the
receiving side; both posts-core's and feed-svc's routes call `int(
x_user_id)` directly. A non-numeric `X-User-Id` reaching either service
-- which should be impossible through the gateway's own path, since it
only ever writes an integer user id there -- would raise an unhandled
`ValueError` and surface as a 500, not a clean 400. This is a known,
accepted edge rather than something this stage hardens, since the only
way to reach it through the real system is a bug in the gateway itself,
not anything a client can trigger.
