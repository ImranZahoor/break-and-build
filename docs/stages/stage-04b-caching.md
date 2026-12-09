# Stage 04b: caching, its failure modes, and their mitigations

Stage 04a spread read load across a replica; stage 04a3 bounded how long
a slow query can hold a connection. This stage attacks the same read
pressure from a different angle: skip the database for a read
altogether, once it's known to be warm, using Redis (already in the
stack for sessions) as a read-through cache in front of `GET
/posts/{id}` (`src/echo/cache.py`, `src/echo/routers/posts.py`). Off by
default (`CACHE_ENABLED=false`), so existing behavior is unchanged until
a stage profile turns it on.

## Cache-aside, and why it is the default pattern

Cache-aside (also called "lazy loading") puts the application, not the
cache, in charge of filling itself: on a read, check the cache first; on
a hit, return it; on a miss, go to the database, then write the result
into the cache before returning it. `RedisCache.get_or_set` in
`cache.py` is exactly this, three steps, in order: read, miss, fill.

This is the default pattern for three reasons that matter more than any
specific numbers:

- **It only caches what is actually read.** A key nobody ever requests
  never gets written to the cache at all. Compare that to warming the
  cache ahead of time for everything that *might* be read: cache-aside
  spends no memory or writes on data nobody asked for.
- **A cold or missing cache degrades to "just use the database".** If
  Redis is empty, slow, or down, cache-aside's natural behavior on a
  failed read is to fall through to the loader -- see `NoOpCache` and
  `RedisCache`'s fail-open handling in `cache.py`: any Redis error is
  logged and swallowed, and the loader runs as if the cache didn't
  exist. The application never needs the cache to be up in order to
  work; the cache can only make it faster, never required.
- **Invalidation is explicit and local to the write that caused it.** A
  like changes a post's `like_count`, so the like/unlike handlers in
  `social.py` call `cache.invalidate(post_cache_key(post_id))` right
  where the write happens. The next read for that key simply misses and
  refills from the now-current database row. There's no background
  process, no TTL tuning required to paper over staleness; the write
  that invalidated the data and the read that will see fresh data are
  connected by one explicit call.

The cost of cache-aside is the mirror of its benefit: the first read
after a miss always pays the full database cost (plus now a cache write
on top), and every write that matters has to remember to invalidate (or
accept staleness up to the TTL). Both of those costs are visible and
named in `docs/stages/stage-04b-findings.md` (Part 1).

## Write-through and write-behind: the alternatives, briefly

Cache-aside is a *read*-side pattern. Two other patterns exist for
keeping a cache in sync on the *write* side, and are worth naming even
though Echo doesn't need either one here:

- **Write-through**: every write goes to the cache and the database
  together, as one logical operation, before the write is considered
  done. The cache is never stale, because it's updated synchronously
  with the source of truth. The cost is that every write now pays for
  two operations instead of one, and a cache write that fails has to be
  decided one way or another (fail the whole write, or accept a
  cache/database mismatch). This fits data that is read immediately
  after being written and where that read must never see stale data --
  the write latency cost is worth paying for that guarantee.
- **Write-behind** (write-back): a write goes to the cache immediately
  and is considered done from the caller's point of view; the write to
  the database happens later, asynchronously, often batched with other
  writes. This is the fastest write path and can absorb bursts of
  writes the database couldn't handle one at a time, but it means the
  cache is briefly the only place the write exists -- a crash before the
  deferred write lands loses it. This fits very high write volume where
  some risk of losing the most recent writes on a crash is acceptable
  (metrics counters, view counts, anything where "probably correct, lost
  a few seconds on a crash" beats "slow because every write waits on the
  database").

Echo's like count is read far more than it's written and losing a like
on a crash is a real but survivable cost, which is exactly the profile
cache-aside fits: optimize the (much more frequent) read, invalidate
explicitly on the (much rarer) write, and never put the cache between
the write and its durability.

## Failure modes, and what closes each one

A cache sitting in front of a database doesn't just add a fast path; it
adds new ways for the request path to misbehave. Three distinct failure
modes, and what Tasks 2 and 3 of this stage added against each:

- **Stampede** (a.k.a. "thundering herd"): a hot key expires (or is
  cold to begin with) and many concurrent requests all miss at once, and
  without coordination every one of them independently calls the
  loader, so the database sees N queries for what is logically one
  cache fill. **Mitigation: single-flight.** `RedisCache` keeps an
  in-process `asyncio.Lock` per key; the first caller to miss holds the
  lock and runs the loader, every other concurrent caller waits on the
  same lock and then re-reads the now-warm cache instead of also
  calling the loader. `docs/stages/stage-04b-findings.md` (Part 2) shows
  this bounding 20 concurrent misses on one key to 1 database query,
  both in isolation (a lock-free implementation run side by side with
  the shipped one) and live against the real app. The bound is per key
  per app instance, not across instances -- see the caveat in `cache.py`'s
  module docstring.

- **Penetration**: a key that will *never* resolve (a post id that
  doesn't exist, or never will) is not a cache hit or a cache miss in
  the usual sense -- there's nothing to cache -- so every request for it
  falls straight through to the database, forever, no matter how many
  times it's asked. **Mitigation: negative caching.** When a loader
  signals "no value" (`cache.py`'s `NotFound`) and a caller passes
  `negative_ttl`, `get_or_set` caches that fact itself (a marker distinct
  from any real value) for a short, separate TTL, so repeat requests for
  the same missing key are answered from the cache instead of the
  database until that TTL expires. `docs/stages/stage-04b-findings.md`
  (Part 3) shows five requests for a missing post costing one database
  query, not five. The negative TTL is kept much shorter than the
  positive one (`cache_negative_ttl_seconds` defaults to 5s against
  `cache_ttl_seconds`'s 60s) because the cost of a wrong negative answer
  (a key that just became real but is still reported missing) should be
  bounded tightly.

- **Avalanche**: a batch of keys written at the same moment, with the
  same nominal TTL, all expire at the exact same instant, so the next
  read for any of them all miss together and the database takes a burst
  of simultaneous queries where it would otherwise have taken one at a
  time, spread out. **Mitigation: TTL jitter.** Every write through
  `RedisCache` (positive or negative) spreads its actual TTL by up to
  10% around the requested value (`_jittered_ttl` in `cache.py`), so
  entries written together don't all land on the identical absolute
  expiry. `docs/stages/stage-04b-findings.md` shows jittered TTLs
  directly (`post:10` wrote with a nominal 8s TTL landed at 7s in Redis);
  the dedicated unit test (`tests/test_cache_negative.py`) writes 30
  entries with the same nominal TTL and asserts their actual TTLs are
  not all identical, bounded within the jitter fraction.

Single-flight, negative caching, and TTL jitter are independent
mitigations for independent problems; a stampede on a real key, a flood
of requests for a key that doesn't exist, and a batch of keys expiring
in lockstep are three different shapes of the same underlying risk --
concurrent demand outrunning the rate at which the cache can be
refilled -- and each needed its own fix rather than one fix covering
all three.

## The hot-key (celebrity) problem, named

All three mitigations above bound how much a key's *expiry* or *absence*
can cost. None of them touch a different problem: a single key that is
simply read far more often than every other key, all the time, not just
around an expiry -- the "hot key" or "celebrity" problem (named for the
case that makes it vivid: one celebrity's post getting a disproportionate
share of all traffic on the whole system).

Caching alone does not solve this, and it's worth being precise about
why. Caching reduces *how often a key's value has to be recomputed from
the database*; it does nothing about *how many requests still have to be
served*, and in a real deployment (Redis Cluster, or any sharded cache)
one key lives on exactly one node, the way one row lives on one
database. Every request for that key, no matter how warm it is, still
has to reach that one node, be it Redis or an in-memory cache inside one
app process. A hot enough key can saturate that single node's CPU,
network, or connection limit entirely on its own, with every other key
sitting idle on every other node. Sharding (which is what spreads normal
load across nodes) makes this worse, not better, for the one key it
doesn't help: a hot key doesn't get split across shards, it just picks
one shard to overload.

This is out of scope to fix in this stage -- Echo's traffic doesn't
produce a real hot key, and the fix looks different from everything
above. The honest mitigations are local, not more caching of the same
kind: a small in-process cache in front of the shared cache (so most
requests for the hot key never leave the app instance that served them
last), replicating the hot key's value to multiple cache nodes and
picking one at random per request (trading one overloaded node for N
lightly loaded copies), or recognizing that a key is hot at request time
and routing around the shared cache for it specifically. Naming the
problem matters more than solving it here: a team that only knows
cache-aside, single-flight, negative caching, and jitter will correctly
conclude their cache is working as designed right up until one key takes
the whole tier down, because every metric that tracks hit rate and miss
rate looks fine -- the hot key *is* a hit, every time, on the one node
that happens to hold it.

## Decision rules

- **Cache what is read far more than it changes.** The bigger the gap
  between read frequency and write frequency, the more a cache-aside
  layer pays for itself: `like_count` on a post is read on every fetch
  and written only on a like/unlike, which is the shape cache-aside is
  for. A value that changes about as often as it's read gains little
  from caching and adds an invalidation obligation for no real payoff.

- **Always have an invalidation story, even if it's "wait for the
  TTL."** A cache with a write path and no invalidation plan will serve
  stale data for up to its full TTL after every write, silently. Decide
  deliberately whether that's acceptable (and set the TTL accordingly)
  or whether the write needs to invalidate explicitly, the way
  like/unlike do here. "We'll add invalidation later" is how a cache
  quietly becomes a source of bugs that look like database bugs.

- **Never let a cache failure take down the request path.** The cache
  is an optimization layered on top of the database, not a dependency
  the request can't function without. Every Redis operation in
  `cache.py` fails open: a read, write, or delete that raises is logged
  and swallowed, and the request proceeds as if the cache weren't there.
  A loader's own exceptions (a real database error) still propagate --
  the cache failing open does not mean errors from the actual data
  source are hidden, only that the cache's own unavailability can never
  be the reason a request fails.
