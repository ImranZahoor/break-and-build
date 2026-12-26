# Stage 04d: concurrency control for the Drops claim

Every earlier stage has shadowed around one deliberate bug: the stage-01
Drops claim reads `claimed_count`, checks it against `capacity` in Python,
and then writes back `claimed_count + 1` -- three separate steps, none of
them atomic with each other, with a database round trip in between. Two
concurrent claimants can both read the same `claimed_count`, both pass the
capacity check, and both write a claim. This stage finally fixes that, and
uses it as the live example for the concurrency-control toolkit: optimistic
and pessimistic fixes, deadlocks and lock ordering, and distributed locks
with fencing tokens.

## The race: check-then-act, lost updates, and double-booking

The naive claim (`drops_service.py`'s `_claim_naive`, kept as the default
strategy on purpose) is a textbook check-then-act race, also called
time-of-check-to-time-of-use (TOCTOU): the decision ("is there room?") is
made based on a value that can be stale by the time the decision is acted
on, because nothing stops another transaction from changing that value in
between. Concretely, with `claimed_count` starting at 4 and `capacity` at
5:

1. Claimant X reads `claimed_count = 4`, sees `4 < 5`, decides to proceed.
2. Claimant Y reads `claimed_count = 4` (X hasn't committed yet), also sees
   `4 < 5`, also decides to proceed.
3. X inserts its `DropClaim`, sets `claimed_count = 5`, commits.
4. Y inserts its `DropClaim`, sets `claimed_count = 5` -- not `6`, because
   Y computed `4 + 1` in Python from the stale value it read, not from
   whatever the row holds *now*. Y commits.

Two claims now exist (`drop_claims` has two rows for this drop) but
`claimed_count` reads 5, as if only one claim happened. This is a lost
update: X's increment is silently overwritten by Y's, because Y's write was
computed from a read that happened before X's write landed. The practical
symptom is double-booking -- more successful claims than the resource
actually has room for -- and the practical trap, proven directly in
`docs/stages/stage-04d-findings.md`'s Part 1, is that the lost-update
counter can converge to a number *below* capacity even while the
`drop_claims` table holds many more rows than capacity allows. Anyone
debugging this by only looking at `claimed_count` would conclude nothing is
wrong; the counter is the wrong place to look, because it's exactly the
value the race corrupts.

## The fixes: optimistic, pessimistic, and unique-key

There are three different tools here, and the stage keeps all three
visible rather than picking one and calling it the only fix.

**Pessimistic: hold a row lock for the whole decision.**
`_claim_row_lock` issues `SELECT ... FOR UPDATE` on the drop row before
reading `claimed_count` at all. Postgres blocks any other transaction's
`FOR UPDATE` on the same row until the first transaction commits or rolls
back, so the second claimant's read of `claimed_count` can never be stale
relative to the first claimant's write -- by the time it gets the lock, the
first claimant's commit has already happened and the row it reads reflects
it. The tradeoff is serialization: every claimant on one drop now
literally queues behind the lock, one at a time, no matter how briefly each
transaction actually holds it. For a single hot row under very high
fan-in, that queue is real and visible (see Known limits below, and the
transient connection error in the findings doc's Part 3 run).

**Optimistic: don't lock, let the database's own atomic update do the
check.** `_claim_atomic` never reads `claimed_count` into Python at all.
It inserts the speculative claim row first, then issues one statement:

```sql
UPDATE drops SET claimed_count = claimed_count + 1
WHERE id = :drop_id AND claimed_count < capacity
```

`claimed_count = claimed_count + 1` is a relative increment computed by
Postgres from whatever the row holds at the instant the statement runs, not
a value carried over from an earlier Python read -- there is no window
where a stale read can get written back, because there was never a read to
go stale. If the `WHERE` clause's capacity check fails, the statement
matches zero rows and the transaction rolls back (undoing the speculative
insert, so a sold-out claimant leaves no orphan `DropClaim`). No row lock
is held across a check; the "check" and the "act" are the same atomic
database statement. This is usually the more scalable of the two -- it
doesn't serialize claimants against each other the way holding a lock
does -- but it depends on the capacity invariant being expressible as a
single `WHERE` clause on one row, which a Drop happens to be.

**Unique-key: let the database reject a bad state outright.** This stage
doesn't invent a new example for this -- it's already live in `DropClaim`'s
schema. `DropClaim`'s primary key is the composite `(drop_id, user_id)`,
not a surrogate id. That single design choice is what makes "the same user
claiming the same drop twice" impossible to insert, full stop, regardless
of which claim strategy is selected: a second insert for the same pair
hits the PK and raises `IntegrityError` at the database level, which every
strategy catches and reports as `AlreadyClaimed`. No Python check, race or
otherwise, is actually load-bearing for that invariant -- the composite key
is. This is the same tool `models.py`'s `Like`/`Follow` composite keys use
for their own idempotent-insert guarantees; it's the right tool whenever
the invariant is "this exact combination can exist at most once," which a
unique constraint (or a composite PK, the same thing with an index) can
enforce without any application-level locking at all.

### Why not a `CHECK (claimed_count <= capacity)` constraint

A database-level `CHECK` constraint enforcing `claimed_count <= capacity`
would also stop the oversell -- any transaction that tried to push
`claimed_count` past `capacity` would fail the constraint and roll back
instead of committing. It is a real option, and in a production system it
is a reasonable belt-and-suspenders addition even alongside `atomic` or
`row_lock`. It is deliberately not added here by default, for one reason:
it would change what the *naive* strategy's failure looks like. Right now,
the naive strategy's bug is silent -- it commits successfully and oversells
without ever raising an error, which is exactly what makes it worth
demonstrating (a bug that announces itself with a stack trace stops being a
useful lesson about lost updates). A `CHECK` constraint would turn that
same race into a hard database error on whichever racing transaction tries
to commit last, which is a different (and in production, probably better)
failure mode, but it would quietly fix the naive strategy out from under
this stage's teaching example rather than leaving it to actually oversell
the way the findings doc demonstrates.

## Deadlocks, livelocks, and consistent lock ordering

Taking a row lock solves the single-row race, but taking *more than one*
row lock, in more than one order, opens a different failure mode:
deadlock. `tests/test_drop_deadlock.py` reproduces a real one. Transaction
1 locks drop `a` then tries to lock drop `b`; transaction 2 locks drop `b`
then tries to lock drop `a`, at the same time. If transaction 1 gets `a`
and transaction 2 gets `b` before either reaches for its second lock, each
is now waiting for a lock the other one holds -- a wait cycle, with no way
for either to proceed. Postgres actually detects this (it runs a periodic
deadlock-detection check, `deadlock_timeout`, 1 second by default) and
picks one transaction as the victim, aborting it with `deadlock_detected`
(SQLSTATE `40P01`) so the other can proceed. That's deadlock: nothing
hangs forever, because Postgres breaks the cycle itself, but one side's
work is thrown away and has to be retried.

A livelock is the same wait-cycle *shape* of problem with a different
symptom: instead of blocking forever, both sides keep actively retrying
and backing off in a pattern that never actually makes progress -- busy,
not stuck, and just as unproductive. Echo doesn't have a livelock example
to point at (the deadlock above is resolved by Postgres's own detector, not
by an application-level retry loop that could livelock), but it's worth
naming as the sibling failure mode: anywhere a retry-on-conflict pattern is
hand-rolled instead of relying on the database's deadlock detector, a
livelock is the risk to watch for.

The actual fix for the deadlock, proven in the second half of the same
test file, is consistent lock ordering: `lock_drops` (`drops_service.py`)
always sorts the requested ids ascending and locks them in that order,
*regardless of what order the caller named them in*. If every transaction
that needs to lock more than one drop goes through `lock_drops`, two
transactions contending for the same two rows always request them in the
same relative order -- lowest id first -- so neither can ever be holding
the second row's lock while waiting for the first. A wait cycle requires
at least two lock-holders waiting on each other in a cycle; with every
acquirer using the same order, that cycle can't form. This is the general
answer to deadlocking on multiple locks: pick one global order (by id,
here) and never deviate from it, no matter which order a given call site
happens to need the locks in logically.

## Distributed locks, fencing tokens, and zombie writes

Everything above assumes one database holding the actual lock. `locking.py`
is a different case: `DropLock` is a Redis-backed mutual-exclusion lock for
coordinating work across *processes*, not rows inside one transactional
database. It is deliberately not wired into the claim path -- see the next
section for why -- and exists on its own as the 4d.4 teaching payload.

The mechanism: `acquire` does `SET key value NX PX ttl_ms` -- set the key
only if it doesn't already exist, with an expiry. That `NX` is what makes
two concurrent `acquire` calls mutually exclusive (only one `SET ... NX`
can win on the same key), and the `PX` expiry is what keeps a crashed
holder from locking the key forever, since nothing else about a distributed
lock can know its holder died.

That same expiry is also the mechanism's weak point, and it has a name:
the zombie write. Holder A acquires the lock, then stalls for some reason
(a GC pause, a slow network call, a scheduler preempting the process) long
enough that its lease (`ttl_ms`) expires before it actually does the work
the lock was protecting. Holder B now acquires the same, now-free key and
proceeds. When A finally wakes up, it has no way to know its lease expired
-- from A's own point of view, it still holds the lock, because nothing
ever told it otherwise -- and if it goes ahead and writes, it can clobber
whatever B already did. That write from A is a zombie write: a write from
a holder that is, as of the moment it actually executes, no longer
legitimately the holder of anything.

A fencing token is the fix, and the important thing about it is *where* it
fixes the problem: not by preventing A from attempting the zombie write
(nothing can prevent that -- A genuinely doesn't know its lease expired),
but by making the thing being protected reject it. `acquire` hands out a
monotonically increasing integer every time it's called, win or lose
(`INCR` on a `{key}:fence` counter), so two successful acquisitions of the
same key are always strictly increasing even with losing attempts in
between. `FencedResource.write` (an in-memory stand-in for whatever a real
distributed lock would be protecting -- a file, an external API call, a
row in a system the lock can't take a real transaction against) only
accepts a write whose token is *higher* than the highest one it has already
seen. A's stale token from before B ever acquired the lock is lower than
B's, so `FencedResource` rejects A's write outright, even though A still
believes, locally, that it holds the lock. The lock's job was only ever to
make the common case (no contention) cheap and orderly; the fencing token
is what actually makes the protected resource safe against the rare case
where the lock's own guarantee broke down.

### The honest caveat: a single Redis node is not a correctness guarantee

`make_drop_lock_redis` points `DropLock` at one Redis node. That is a real
weakness worth naming rather than glossing over: if that one node fails
over to a replica (or restarts, or loses the key due to an eviction or a
persistence gap) while a lock is held, the new node has no memory that the
lock was ever acquired -- a second holder can acquire what looks like the
same lock on the new node immediately, with no fencing-token discontinuity,
because as far as the new node is concerned nothing was ever held. This is
exactly the failure mode the Redlock algorithm (acquiring the lock against
a majority of several independent Redis nodes, not just one) was designed
to address, and exactly the design that drew real, substantive criticism
(most notably from Martin Kleppmann) arguing that even Redlock doesn't
provide the safety guarantee it's sometimes assumed to provide, because
clock and GC-pause assumptions underlie the whole scheme either way. This
repo does not take a side in that debate by implementing Redlock -- doing
so would add real operational complexity (multiple independent Redis
nodes) for a lock this codebase doesn't even use in its own request path.
The honest position is: a single-node Redis lock like `DropLock` is good
enough for coordinating *best-effort* work across processes (for example,
"only one worker instance should run this periodic cleanup job right now"
-- a duplicate run is wasteful, not catastrophic), and is not something to
reach for when the actual correctness property needed is "this invariant
must never be violated," which is what the Drops claim needs.

### When to reach for a distributed lock versus a database lock

Echo's own Drops claim is the concrete answer to "which one do I use": it
is a single invariant (`claimed_count <= capacity`) guarded by a single
transactional database, so `row_lock` or `atomic` -- a real database
transaction -- is the right tool, and `DropLock` is not wired into the
claim path for exactly that reason. A distributed lock earns its keep once
the thing being coordinated is *not* reachable by one database transaction
at all: multiple server processes racing to be the one that runs a
particular cron-like job, multiple instances all about to call the same
non-transactional third-party API and needing at most one of them to
actually call it, or any case where "the resource I need to protect" lives
outside any single database's ACID boundary. If a single Postgres (or
whatever RDBMS) transaction can already see and lock everything the
invariant depends on, reach for that first -- it is simpler, it doesn't
carry the single-node-failure caveat above, and it's what this stage's own
Drops fix demonstrates directly.

## Decision rules

- **If the invariant can be expressed as a `WHERE` clause on rows inside
  one database transaction, fix it there** -- a conditional atomic update
  or a `SELECT ... FOR UPDATE`, not a distributed lock. Echo's claim is the
  example: both `atomic` and `row_lock` close the race entirely inside
  Postgres, with no other system involved.

- **Prefer the optimistic conditional update over a held row lock when the
  invariant fits in one `WHERE` clause**, because it doesn't serialize
  every claimant against each other the way holding a lock for the whole
  decision does. Reach for the row lock instead when the decision genuinely
  needs to read-and-reason over more than what one atomic statement's
  `WHERE` clause can express.

- **Use a unique constraint (or a composite primary key) for "this exact
  combination can exist at most once," and don't guard it with
  application-level logic at all.** `DropClaim`'s `(drop_id, user_id)` PK
  is the live example: no claim strategy's own Python code is actually
  what prevents a double claim; the database's own uniqueness check is.

- **Whenever more than one lock is acquired in the same logical operation,
  acquire them in one global, consistent order every time** (ascending id,
  here), never in whatever order a particular call site happens to name
  them. That's what turns a possible deadlock into an impossible one,
  rather than something to detect and retry around.

- **Reach for a distributed lock only when the thing being coordinated
  lives outside any single database transaction's reach** -- coordinating
  work across processes against a resource a database transaction can't
  take a lock on. Treat a single-node lock like `DropLock` as good for
  best-effort coordination, not as a substitute for an actual correctness
  guarantee; know that guaranteeing correctness under node failure is what
  Redlock (and its own, genuinely contested, multi-node tradeoffs) is
  trying and, per real critique, arguably failing to fully deliver.

## Known limits

`row_lock` serializes every claimant on the same drop through one row's
lock, one at a time, for as long as each transaction holds it. Under very
high concurrent fan-in on a single hot drop, that queue is real -- the
findings doc's Part 3 run hit a transient client-side connection error on
its first attempt under exactly this condition, with 30 concurrent
claimants queuing behind both the row lock and the app's own connection
pool (`db_pool_size` + `db_max_overflow`). This is a deliberate property
of the strategy, not a bug to be patched here: `atomic` exists specifically
as the alternative that doesn't pay this cost, and a real system under
sustained high fan-in on one hot resource would reach for `atomic`
(or redesign the resource to not have one single hot row at all) rather
than tune `row_lock` harder.

`DropLock`'s `release` uses a Redis `WATCH`/`MULTI`/`EXEC` transaction
instead of a Lua `EVAL` script to atomically check-then-delete only its own
token's lock key. This is a deliberate substitution, not a weaker fallback
(see `locking.py`'s module docstring): this repo's `fakeredis` build has no
`lupa`, the optional dependency `fakeredis` needs to run Lua, so `EVAL`
isn't available under test, and `WATCH`/`MULTI`/`EXEC` gives the identical
atomicity guarantee against both `fakeredis` and a real Redis server
without needing it.

`DropLock` is not wired into the Drops claim path and `drop_lock_enabled`
defaults to `false`. This is the stage's central constraint, not an
oversight: every pre-04d test and every existing claim behavior is
unchanged by this stage's work, and the distributed lock exists purely as
an isolated teaching module (see "When to reach for a distributed lock"
above for why it would be the wrong tool for this specific claim even if
wired in).

This stage does not implement Redlock's multi-node acquisition, and does
not add a `CHECK (claimed_count <= capacity)` constraint by default (see
"Why not a CHECK constraint" above) -- both are real, legitimate production
options named directly in this doc rather than silently left out.
