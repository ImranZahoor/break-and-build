# Stage 05d: should you actually do this?

05a through 05c built a real split, made the one new cross-service call
safe, and made the result findable and debuggable. None of that work
asked the question that actually matters before any of it: was splitting
Feed out the right call in the first place? This stage is that question,
answered on Echo's own measured numbers, not on vibes about
microservices.

## The case for the split

The fan-out/feed read is the one piece of Echo whose load profile and
scaling needs genuinely differ from the rest of the app. It's read-heavy
in a way posts and follows are not, it can be served entirely out of
Redis with no join, and nothing about scaling it -- more replicas, a
different cache strategy, a faster datastore -- requires touching the
code that handles signup, auth, or posting. Pulling it into its own
service means it can scale independently (more feed-svc replicas without
touching posts-core), deploy independently (a feed-svc release doesn't
need to redeploy the whole app), and fail independently (feed-svc being
slow doesn't, by itself, take down login or posting). That's a real
argument, not a rationalization -- it is why 05a drew the boundary where
it did and not somewhere arbitrary.

At larger organizations the same argument has a second half: service
boundaries end up mapping to team ownership. If a team owns the feed and
a different team owns posts and the social graph, a service boundary is
also an organizational boundary -- each team can ship on its own
schedule, on its own stack, without blocking on the other's release.
This is Conway's law in its usual direction: a system's structure tends
to mirror the communication structure of the organization that builds
it, which means a genuine team split is itself a reason to consider a
service split, independent of load. Echo has no teams -- it's one
author, one repo -- so this half of the argument is named, not
demonstrated.

## The case against, on Echo's own numbers

Everything that follows is the bill for drawing that one boundary, and
Echo paid every line of it.

**Every cross-service call is a new latency cost.** The findings doc
measured the identical `GET /feed` on both topologies, same one-post
feed, same warmed 100-request run: the monolith's median was 1.95ms, the
split's was 5.64ms -- roughly 3x slower, and the same roughly-3x gap held
at p95 (3.40ms vs 10.49ms). That gap is not a bug to fix; it's the
structural cost of the boundary. The monolith's `GET /feed` is one
process doing one Postgres query. The split's `GET /feed` is
client -> gateway -> feed-svc -> posts-core and back: two extra network
hops, each with its own connection and serialization overhead, on a
request the monolith served with zero hops past the client's own
connection. On one laptop's loopback that's two to four milliseconds;
across a real network, or under load where the extra hop means an extra
connection pool to exhaust, the same structural gap gets worse, not
better.

**Every cross-service call is also a new failure mode -- and new failure
modes demand new work just to stay safe and debuggable.** The timeout
and circuit breaker built in 05b exist only because feed-svc's hydrate
call to posts-core is a way `GET /feed` can now hang or fail that the
monolith's in-process query structurally could not. The gateway, the
discovery registry, and the trace id built in 05c exist only because a
split creates two problems the monolith never had: a client now needs
one address to find a system that used to be one process, and a single
request now spans three independently-logging processes that need a
shared id just to be followable at all. None of 05b or 05c made Echo do
anything new for its users -- they made the split merely as safe and
debuggable as the monolith already was for free. That's a tax, not a
feature.

**A single database transaction became an eventual-consistency saga.**
Before the split, `POST /posts` writing the post and writing the
fan-out work was one Postgres transaction: both commit or neither does.
After the split, the post and the timeline write are two operations in
two stores with no shared transaction, so 05a had to build an outbox
producer and a worker consumer and prove, with a planted failure, that
the saga actually keeps the timeline consistent instead of silently
dropping events. That machinery exists purely to re-earn a guarantee the
monolith had by construction.

**More deployables, more stores, more to monitor.** Part 3 of the
findings counted this directly: a working, fanned-out feed needs four
pieces in the monolith -- `app`, `worker`, `db`, `redis` -- and seven in
the split -- `gateway`, `posts-core`, `posts-core-relay`, `feed-svc`,
`feed-worker`, `redis`, `db`. Three of those extra three pieces
(`posts-core-relay`, `feed-worker`, and a `redis` now load-bearing for
four services instead of one) have no HTTP surface of their own to curl
-- nothing to check except logs and metrics that didn't need to exist
before. Seven things to build, deploy, and keep alive is a bigger
operational surface than four, for a system that, on this workload,
does not need it.

## The synthesis

Stages 01 through 04e spent the whole first four modules making one
deployable fast and resilient under real load: more replicas (04a),
caching (04b), queues for background work (04c), correct concurrency
control under contention (04d), and sharding the keyspace across
multiple databases (04e) -- all of it inside one app, one process model,
one thing to deploy. That's not a simplified version of the real
answer; for most systems, at most scales, a well-scaled modular monolith
*is* the real, permanent answer. It has one transaction boundary, one
log stream, one thing to deploy, and every one of the four scaling
techniques Module 4 built is available to it without a single network
hop added.

You reach for a split only for the specific component whose scaling
needs, or deploy cadence, or team ownership genuinely diverges from the
rest -- and only after the monolith has actually been pushed to its
limits with the tools Module 4 built, not before. Module 5 split exactly
one piece of Echo -- the one piece that passed that test, the read-heavy,
independently-scalable feed -- and still paid a measured 3x latency cost
on that one read path and nearly doubled the operational surface needed
to run it. That is the honest price of splitting even the single best
candidate for it. A system that split everything -- auth, posts, likes,
drops, follows, each its own service -- for a workload Echo's one
Postgres and one Redis handle comfortably would be paying that same bill
many times over for no load-bearing reason at all.

## Decision rules

- **Split a component out when its scaling needs genuinely diverge from
  the rest of the system.** A component that's read-heavy where the rest
  is write-heavy, or that needs a different datastore shape, or that
  needs an order of magnitude more replicas than everything else, is a
  real candidate -- Echo's feed read is this course's example.

- **Split when deploy cadence or team ownership genuinely diverges.** If
  a component ships on a different schedule than the rest, or a
  different team owns it and needs to ship without coordinating every
  release with everyone else, that's Conway's law pointing at a real
  boundary -- not a justification on its own, but a second, independent
  reason alongside the first.

- **Split only after the monolith has actually been pushed to its
  limits.** Module 4's toolkit -- replicas, caching, queues, concurrency
  control, sharding -- is what "pushed to its limits" means here. A
  split that happens before any of that has been tried is paying 05a/
  05b/05c's tax to solve a problem the monolith was never actually asked
  to handle.

- **Do not split for tidiness, for a resume, or before a concrete
  problem demands it.** Cargo-culting a microservices architecture
  because it's what large companies run, or treating "microservices" as
  a destination to arrive at rather than a tool to reach for when a
  specific boundary earns it, produces exactly Echo's bill (a 3x slower
  read, three more deployables, a saga where a transaction used to be)
  with none of Echo's reason for paying it.

- **Every cross-service call you add is a latency cost and a failure
  mode you must then invest to tolerate.** Budget for that investment up
  front -- 05b's timeout and breaker, 05c's gateway, discovery, and
  tracing are not optional polish on a split; they are what a split
  costs beyond the network hop itself, and skipping them doesn't remove
  the cost, it just makes the split's new failure modes invisible until
  they happen in production.

## Known limits

Echo's split is one service, for teaching: Feed came out of the
monolith and everything else stayed. A real split decision also weighs
things this course doesn't exercise -- actual org structure and team
boundaries (Conway's law, named above but never demonstrated with more
than one author), independent deploy pipelines that actually ship on
different schedules, polyglot or runtime needs (a component that
genuinely wants a different language or runtime than the rest), and
data-ownership boundaries that come from real regulatory or
multi-tenant constraints, not from how convenient a diagram looks.

The measured latency numbers are one laptop, one run, on loopback inside
one Docker network -- not a load test, not production hardware, not a
real network segment. The exact milliseconds will not reproduce
precisely elsewhere. What will reproduce is the shape: a split adds at
least one network hop to any request that crosses the boundary, and that
hop is never free. That shape, not the specific 1.95ms or 5.64ms, is the
durable lesson.
