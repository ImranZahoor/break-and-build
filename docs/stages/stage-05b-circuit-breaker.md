# Stage 05b: a timeout and a circuit breaker around the one synchronous cross-service call

05a drew the service boundary and paid for it with an extra hop: every
`GET /feed` now makes a second call, back into posts-core, to hydrate
post bodies. That call was unbounded -- no client-side timeout, nothing
stopping feed-svc from waiting on posts-core for as long as posts-core
takes, including forever. 05a's findings even showed the healthy case
working, but never asked what happens when the one thing `GET /feed`
depends on besides its own Redis is slow or down. This stage asks that
question and answers it with two mechanisms that always travel
together: a bounded timeout on the call itself, and a circuit breaker
that remembers whether that call has been failing and stops making it
when it has.

## Why a synchronous cross-service call needs a timeout

A synchronous call with no timeout borrows its caller's patience
unconditionally. If posts-core takes 50 milliseconds to answer, `GET
/feed` takes 50 milliseconds plus its own Redis read. If posts-core
takes 30 seconds -- overloaded, stuck on a lock, a dependency of its own
gone slow -- `GET /feed` takes 30 seconds too, not because feed-svc did
anything wrong, but because it never told the call how long it was
willing to wait.

That's the mechanism by which one slow dependency becomes everyone's
slowness: feed-svc's request workers each block on their own hydrate
call, there are only so many of them, and every one of them stuck
waiting on posts-core is one fewer available to serve any other
request -- including requests that have nothing to do with the degraded
dependency. Once enough workers are blocked, the queue behind them
backs up, and a slow dependency stops being a slow dependency and
becomes an outage of the service that was calling it. `HYDRATE_TIMEOUT_
SECONDS` (`services/feed_svc/config.py`, default `2.0`) cuts that
borrowing off at a fixed point: `http.post(..., timeout=HYDRATE_
TIMEOUT_SECONDS)` in `get_feed` means feed-svc's own worker is tied up
for at most two seconds no matter how long posts-core actually takes,
and what it does with that bounded failure -- degrade instead of
propagate -- is the other half of this stage (see below). A timeout by
itself doesn't fix anything; it just guarantees the failure is bounded
instead of open-ended, which is the precondition for everything else
here working.

## The cascade a timeout alone doesn't stop

A timeout bounds one call. It doesn't stop feed-svc from trying again,
and again, on the very next request, and the one after that, each
paying the same bounded-but-still-real cost -- two seconds of a
worker's time, every single read, for as long as posts-core stays
unhealthy. Under real load that's its own problem: a dependency that's
genuinely struggling (not dead, just slow or overloaded) gets hammered
with exactly as much traffic as before, from a caller that now also
burns a timeout's worth of time on every attempt instead of failing
immediately. The caller's own workers stay just as tied up as they
would without the timeout, only in fixed two-second increments instead
of unboundedly -- better, but still a cascade waiting to happen if
traffic is high enough that two seconds per worker per request adds up
faster than workers free up. The timeout bounds the damage per call; it
does nothing to stop the calls from continuing to happen once the
pattern is "failing repeatedly," which is exactly the gap a circuit
breaker is built to close.

## The circuit breaker's three states

`services/feed_svc/circuit.py::CircuitBreaker` is a small, pure state
machine -- no I/O, a clock injected so tests can move time without
sleeping -- with three states:

- **Closed**: the normal state. `allow()` returns `True` unconditionally;
  every call to posts-core is attempted. Each failure increments a
  consecutive-failure counter (`record_failure()`); each success resets
  it to zero (`record_success()`). Closed is "trusting the dependency,"
  and it stays trusting right up until the failures accumulate.
- **Open**: once consecutive failures reach `BREAKER_FAIL_THRESHOLD`
  (default `5`), the breaker opens and records when. While open,
  `allow()` returns `False` without the caller ever attempting the call
  -- no HTTP request, no timeout paid, nothing. Open is "don't bother,"
  and it stays that way until `BREAKER_RESET_SECONDS` (default `10.0`)
  have passed since it opened.
- **Half-open**: the first `allow()` call after the reset window has
  elapsed returns `True` exactly once, moving the breaker to half-open --
  a single trial call, not a flood. If that trial succeeds
  (`record_success()`), the breaker closes and resumes normal traffic.
  If it fails (`record_failure()`), the breaker reopens immediately and
  the reset clock restarts from that moment, not from the original open
  time.

`feed-svc`'s `get_feed` checks `breaker.allow()` before it ever
constructs the `http.post(...)` call: if `allow()` says no, it returns
the degraded stub immediately, skipping the network call (and its
timeout) entirely. That `allow()`-before-attempt ordering is the whole
mechanism; everything else is bookkeeping around it.

## Why fast-failing when open protects both services

An open breaker's refusal to even attempt the call is not a
workaround for feed-svc's own convenience -- it protects both sides of
the connection at once. From posts-core's side: a struggling service
getting hit with fewer requests, not the same volume plus retries, is
exactly the breathing room it needs to recover; a breaker that kept
trying on every single `GET /feed` would be adding load to the thing
that's already failing, which is the opposite of helpful. From
feed-svc's side: every call skipped while open is a worker that never
blocks on a timeout at all, available immediately for the next request
instead of tied up for up to `HYDRATE_TIMEOUT_SECONDS`. The breaker
turns "degrade in 2 seconds, every time" into "degrade in
milliseconds, until a cheap, bounded probe says it's safe to try
again" -- which matters more the worse the outage and the higher the
traffic, exactly the conditions under which the degraded path needs to
be as cheap as possible.

## The degraded fallback: a partial feed over a hung or errored one

When the hydrate call fails (timeout, connection error, non-2xx) or
the breaker is open, `GET /feed` still returns `200`, with the
timeline's post ids stubbed out: `[{"id": post_id, "degraded": true},
...]` instead of the full post body. This is a deliberate choice about
what "available" means for a feed: a client that gets ids without
bodies can still render something -- placeholders, a "couldn't load
this post" state, a retry affordance -- and that something is strictly
more useful than either a hung request (the client has no idea whether
to keep waiting) or a `5xx` (the client has no data at all and has to
treat the whole feed as unavailable). The ids themselves came from
feed-svc's own Redis timeline, which never depended on posts-core being
up -- the only thing posts-core's hydrate call adds is the body text,
and that's the only thing missing from a degraded response. Partial
information, honestly labeled (`degraded: true`, not silently stale or
silently wrong), beats both of the alternatives it's standing in for.

## Decision rules

- **Put a timeout on everything you call across the network.** A call
  with no client-side bound borrows the caller's patience
  unconditionally, and "the caller's patience" is a finite resource
  (worker threads, connection pool slots) shared across every other
  request the caller is also trying to serve.
- **Trip fast and recover automatically.** A breaker that takes too
  long to open keeps hammering a struggling dependency past the point
  where that's doing anyone any good; a breaker that needs a human to
  close it again turns every transient blip into an incident. Both the
  threshold and the reset window should be tuned to the dependency's
  actual failure and recovery behavior, not left at whatever default
  felt reasonable.
- **Degrade rather than fail.** When a dependency is unavailable, return
  whatever you can still answer honestly (here: ids without bodies) and
  label it as degraded, instead of either hanging until something else
  gives up or returning an error that throws away data the caller
  already had.

## Known limits

The breaker lives in `app.state.breaker`, one instance per running
feed-svc process. Each replica behind a load balancer has its own
view of whether posts-core is healthy -- one replica can have its
breaker open while another, which happened to get luckier or unluckier
timing on its own consecutive failures, still has its breaker closed
and is still attempting (and paying the timeout for) every call. At
real scale, with many feed-svc replicas, this means the "stop
hammering the dependency" property this stage is built around only
holds per-replica, not fleet-wide -- the dependency can still see
load from every replica whose breaker happens to still be closed,
even while most of the fleet has already given up on it. A shared
breaker (state in Redis, keyed by dependency, read and written by
every replica) or pushing this concern into a service mesh's own
circuit-breaking (a sidecar proxy that already sees every replica's
traffic to a given upstream) is the production step past this
in-process version; neither is built here; this stage is about the
breaker's own state machine and the bounded timeout, not fleet-wide
coordination.

Two complementary patterns are named, not built, because they solve
different problems than this stage's: bulkheads (isolating a pool of
resources -- connections, threads -- per dependency, so a struggling
posts-core can't also starve calls to some other, unrelated dependency
out of the same shared pool) and retry-with-jitter (retrying a failed
call with randomized backoff, which helps for a transient, isolated
failure but is exactly the wrong move against a dependency that's
failing because it's overloaded -- retries just add more load to the
thing already struggling, which is precisely what the breaker's open
state is designed to prevent). Both are real tools for a production
version of this same problem; this stage's scope is the timeout and the
breaker, not the full resilience toolkit.
