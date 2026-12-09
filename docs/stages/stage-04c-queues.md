# Stage 04c: queues, fan-out, idempotency, dead-lettering, and the outbox

Stage 04b took slow *reads* off the request path with a cache. This
stage takes work off the request path a different way: instead of
making a database read cheaper, it moves work that doesn't need to
happen synchronously with the request at all into a background worker,
communicating with it through a queue. `POST /posts` enqueues a job and
returns; a separate process (`src/echo/worker.py`) does the actual work
later. Off by default (`FANOUT_ENABLED=false`), so existing behavior is
unchanged until a stage profile turns it on.

The concrete job this stage moves off the request is fan-out: computing
which users' feeds should show a new post.

## Fan-out-on-read vs fan-out-on-write

The feed has been fan-out-on-read since stage 01: `GET /feed` joins the
follow graph against posts at request time (`social.py`). Every feed
read pays for a join, every time, no matter how many times the same
set of posts has already been read by someone else. This is simple and
correct by construction (whatever the follow graph and the posts table
say right now is exactly what the feed shows), and it's the right
default for a system where reads are infrequent relative to writes, or
where "slightly expensive read" is cheaper to live with than the
alternative below.

Fan-out-on-write flips which side pays. Instead of asking "what does
this user's feed look like" at read time, a worker asks "who needs to
know about this post" once, at write time, and writes the answer
somewhere a later read can fetch directly: `timeline.py`'s precomputed
timeline, one Redis sorted set per user, holding the post ids that
user's feed should show. `GET /feed` with fan-out on (`fanout_enabled`)
is a single `ZREVRANGEBYSCORE` lookup, not a join. Reads get cheap and
flat (one lookup regardless of how many posts exist or how large the
follow graph is); the cost moves to the write, which now has to fan out
to every follower instead of just inserting one row.

That's the tradeoff, named directly: fan-out-on-write trades write
amplification for read simplicity. A post from a user with 3 followers
costs 3 timeline writes. A post from a user with 3 million followers
costs 3 million timeline writes, every single time they post, whether
or not any of those 3 million followers ever opens the app again. The
write that used to be "insert one row" is now "insert one row, plus do
work proportional to the audience" -- and the audience, not the post, is
what decides how expensive the write gets.

### The celebrity fan-out problem, and why real systems go hybrid

That write-amplification cost has a name once it's extreme enough:
the celebrity problem. A user with a very large follower count makes
fan-out-on-write disproportionately expensive for exactly the posts
that account the most, every time they post -- and makes it worse for
everyone else, too, since those jobs are competing for the same queue
and worker capacity as every other, much cheaper, post.

Fan-out-on-read doesn't have this problem (a celebrity's follower count
never shows up in the cost of their own write; it shows up, if
anywhere, spread thin across each follower's own read), which is
exactly why real large-scale systems don't pick one pattern uniformly.
The common answer is hybrid: fan-out-on-write for the overwhelming
majority of users (small follower counts, the write cost is trivial),
and fan-out-on-read for the small number of accounts whose follower
count would make fan-out-on-write too expensive -- a celebrity's posts
get merged into a follower's feed at read time, alongside whatever
their own precomputed timeline already holds from everyone else they
follow. Echo doesn't implement that split (its demo traffic never
produces a real celebrity); naming the threshold and the hybrid answer
matters more than building it for a teaching stage with no account that
needs it.

## At-least-once delivery, idempotency, and why exact ordering is hard

A queue that never loses a job and never delivers a job to more than
one worker at a time (exactly-once, in order) is the easy mental model
and the hard thing to actually build under failure. What Redis Streams
consumer groups give instead -- and what `queue.py`/`worker.py` build on
-- is at-least-once: a message is redelivered to another (or the same)
consumer if it isn't acked in time, but a crash between reading it and
acking it can mean it gets handled more than once.

`worker.py`'s `_handle` only `ack`s a message after its handler returns
successfully (see `read_group`/`ack`/`claim_stale` in `queue.py`); a
handler that raises, or a process that crashes mid-handler, leaves the
message pending and unacked, exactly where `claim_stale`
(`XAUTOCLAIM`) will find it after `fanout_claim_idle_ms` and hand it to
a consumer for another attempt. That's what makes delivery
at-least-once instead of at-most-once: a failed attempt never silently
loses the job.

The price of at-least-once is that "processed" and "processed exactly
once" are different claims, and the handler has to close that gap
itself: `process_fanout_job`'s `add_to_timeline` call is a plain `ZADD`
of a `(follower_id, post_id)` member at a `post_id` score, and `ZADD`
of a member that's already present with the same score is a no-op. A
redelivered message changes nothing the second time, which is why
reprocessing is safe (see `stage-04c-findings.md`'s Part 2). Idempotency
isn't something at-least-once delivery gives you; it's a property the
handler has to be designed to have, deliberately, for whatever side
effect it causes.

Ordering is the other thing at-least-once quietly gives up. Two jobs
for the same follower can be delivered, retried, and reclaimed in a
different relative order than they were enqueued in -- a crash and
retry on job A can land it after job B that was enqueued later but
never failed. `timeline.py` sidesteps needing strict delivery order by
using the post id itself as the sorted-set score: the final state of a
timeline (which posts, in what order) depends only on which `ZADD`s
happened, not on what order they happened in, since the score is
derived from the payload, not from delivery sequence. That's a property
of this specific handler, not something a queue can promise in
general. A handler whose correctness depends on seeing job A strictly
before job B needs its own ordering guarantee (a partition key that
keeps related jobs on the same ordered stream/queue, or a sequence
number the handler checks itself) -- at-least-once delivery alone does
not provide it, and bolting on strict ordering generally costs some of
the parallelism that made using a queue worth it in the first place.

## The dead-letter queue, head-of-line blocking, and poison messages

At-least-once delivery plus unlimited retries has a failure mode of its
own: a poison message -- one whose handler will never succeed, no
matter how many times it's retried (a payload the handler can't parse,
a reference to something that will never exist) -- gets retried
forever. That alone wastes work, but Redis Streams makes it worse:
`claim_stale`'s `XAUTOCLAIM` reclaims a consumer group's pending entries
in stream order, so a poison message sitting unacked at the front of
the pending list is also sitting in front of every message enqueued
after it, as far as reclaiming goes. This is head-of-line blocking: one
bad message doesn't just fail forever, it crowds out every later
message's retry path behind it.

(It does not block every later message's *first* delivery: `read_group`
reads fresh, never-delivered entries independently of the pending
list, which is why a good message enqueued after a poison one still got
delivered immediately in `stage-04c-findings.md`'s Part 3. What a stuck
poison message blocks is specifically the reclaim path -- any other
message that itself needed a retry would have to wait behind it.)

The fix is a dead-letter queue: a bound on retries, and somewhere for a
message to go once it's exceeded that bound, instead of staying in the
group forever. `worker.py`'s `_handle` checks
`queue.get_delivery_count` (`XPENDING`'s `times_delivered`, incremented
by every delivery including reclaims) before running the handler at
all; once that exceeds `fanout_max_attempts`, the message is moved to
`queue.dead_letter_stream`'s stream (the original payload plus a
reason) and acked off the main stream -- which is what actually clears
the head-of-line block, since acking is what removes it from the
pending list `claim_stale` keeps reclaiming from. A dead-lettered
message is not retried again automatically; it sits on its own stream
for a human (or a separate repair job) to inspect and decide what to do
with.

## The dual-write problem and the transactional outbox

`POST /posts` writing a post to Postgres and enqueueing a fanout job to
Redis look like one business operation ("publish this post, and tell
the fanout system about it") but are, underneath, two separate
operations against two separate systems with no shared transaction.
That's the dual-write problem: there is no atomic way to make both
happen or neither happen, so there's always a crash window where one
committed and the other didn't -- a post that exists with no fanout job
ever enqueued (silently missing from every follower's precomputed
timeline), or (with the operations reversed) a job that references a
post that never actually committed.

The fix that keeps both operations inside one atomic boundary is the
transactional outbox: instead of writing to Redis directly,
`posts.py`'s `create_post` writes a row into an `outbox` table
(`models.py`) in the *same* database transaction as the post. Postgres
guarantees the post and its outbox row commit together or roll back
together -- there is no window where one exists without the other,
because committing one row is the same commit as the other. A separate
process, the relay (`worker.relay_outbox`, run every pass of
`run_worker`), is the only thing that ever actually publishes to Redis:
it selects unsent (`sent_at IS NULL`) rows, `XADD`s each one, then marks
it sent.

The relay itself is only at-least-once, not exactly-once, and
deliberately so: it publishes *before* marking a row sent, not after.
If the relay process dies between those two steps, the row is still
unsent and a later pass republishes it -- a duplicate on the stream, but
a harmless one, since the fanout consumer is already idempotent to
redelivery (see above). Marking a row sent before publishing, the
other order, would risk losing the event outright on the same crash --
exactly what the outbox exists to prevent. Between the outbox and an
idempotent consumer, the dual-write problem is closed at both ends: the
database write and the queue write can never drift apart, and a
harmless duplicate on the queue side is absorbed instead of causing
visible damage.

## Decision rules

- **Move work off the request only when the request doesn't need its
  result.** Fan-out matters for a later read, not for the response
  `POST /posts` returns; the author doesn't need their own post fanned
  out to anyone before getting a 201. Work the caller actually needs
  back (validating the post body, saving the uploaded image) stays
  synchronous. A queue is for "needs to happen, not necessarily right
  now," not a general-purpose way to make a slow request feel fast.

- **Pick fan-out-on-write when reads vastly outnumber writes and the
  audience per write is bounded**; pick (or keep) fan-out-on-read when
  writes are rare enough, or audiences large enough, that precomputing
  every reader's view costs more than computing a reader's own view on
  demand. Most social-feed traffic is read-heavy with bounded follower
  counts, which is why fan-out-on-write is the common default -- but
  "bounded" is the load-bearing word; an unbounded audience is the
  celebrity case, and the answer there is hybrid, not "fan-out-on-write
  for everyone."

- **Any handler run under at-least-once delivery must be idempotent to
  its own redelivery**, or redelivery (which *will* happen, under
  normal operation, not just as a rare edge case) causes a visible bug.
  Design the side effect (here, `ZADD` of a value-derived member and
  score) to be safe to repeat, rather than trying to guarantee delivery
  happens exactly once.

- **Bound retries and give failures somewhere to go.** A poison message
  with no retry ceiling is not just wasted work; in a system that
  reclaims in order (like Streams' consumer groups), it can block every
  later retry behind it. A dead-letter queue turns an unbounded, silent
  failure mode into a bounded, inspectable one.

- **Any two writes that must commit together belong in the same
  database transaction, not as two independent operations hoping
  nothing crashes between them.** The outbox pattern is the general
  answer whenever "write to the database" and "tell another system
  about it" need to be atomic but the other system isn't transactional
  with the database.

## Known limits

`run_worker`'s loop (`relay_outbox`, `claim_stale`, `read_group`, each
pass) has no reconnect/retry wrapper around a dropped Redis connection:
if the Redis connection the worker holds is lost mid-loop, the next
operation against it raises, and nothing in `worker.py` catches that at
the loop level and reconnects -- the process dies and needs an external
restart (a process manager, or `docker compose`'s own restart policy)
to come back. This is a deliberate scope cut for a teaching stage, not
an oversight: a production worker would wrap the loop in a
reconnect-with-backoff layer so a transient Redis blip doesn't require
external intervention to recover from. The dockerized `worker` service
depends on `redis` being healthy before it starts (`docker-compose.yml`),
which covers startup ordering; it does not cover a connection dropping
after the worker is already running.
