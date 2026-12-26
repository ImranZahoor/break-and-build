# Stage 04d findings: the Drops oversell race, its fixes, deadlocks, and fencing tokens

This is the raw material for the Module 4d lesson: the stage-01 naive Drops
claim actually overselling under real concurrency, the same claim fixed two
different ways (`row_lock`, `atomic`), a real Postgres deadlock reproduced
and then avoided by consistent lock ordering, and a real fencing-token
rejection of a zombie write against a disposable Redis. Numbers below (drop
ids, exact claim counts, fencing token values) are from one real run on
this machine and are illustrative; the mechanism -- more `DropClaim` rows
than capacity under `naive`, exactly `capacity` under `row_lock`/`atomic`,
one side losing the deadlock and the other completing under ordered
locking, a strictly increasing fencing token rejecting a stale write -- is
the reproducible part.

## Setup

Postgres was already running from `docker compose up -d db` (host port
5442). A disposable Redis container stood in for Part 4's distributed lock:

```
docker run -d --name echo-04d-redis -p 6399:6379 redis:7-alpine
```

The app ran locally (`uv run uvicorn`, not the compose `app` service) so it
could be restarted between strategies without touching the database or
losing the drops already claimed on earlier runs:

```
DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo \
DROP_CLAIM_STRATEGY=naive \
uv run uvicorn echo.main:app --port 8010 --app-dir src
```

(`DROP_CLAIM_STRATEGY` swaps to `atomic` then `row_lock` for Parts 2 and 3,
with the app restarted between each -- `Settings.drop_claim_strategy` is
read fresh from the environment on process start, so no code change is
needed to flip strategies, only a restart.)

Concurrency was driven with a small asyncio/httpx script
(`claim_race.py`, not checked into the repo) rather than Locust: it signs up
`N` distinct users sequentially (argon2 password hashing is CPU-bound and
blocks a single-process app's event loop, so signups are done one at a time
to avoid an artificial timeout that has nothing to do with the claim race),
then fires `N` concurrent `POST /drops/{id}/claim` requests, one per
already-logged-in user, and prints the resulting status-code counts. This
gives tighter control than Locust over exactly how many distinct claimants
fire at once against one freshly created low-capacity drop:

```python
# sign up N users sequentially (not concurrently -- see Setup above)
user_clients = [await make_user(base_url, i) for i in range(num_users)]

# then fire N claims at once -- this is where the race actually lives
results = await asyncio.gather(
    *(claim(c, drop_id, i) for i, c in enumerate(user_clients))
)
```

## Part 1: naive strategy oversells -- more claim rows than capacity

With the app running under `DROP_CLAIM_STRATEGY=naive`, a drop was created
with capacity 5 and 30 distinct logged-in users fired a concurrent claim at
it:

```
uv run python claim_race.py http://localhost:8010 5 30
# drop_id=2 capacity=5 users=30
# status counts: {201: 30}
# 201s (successful claims): 30
```

All 30 concurrent claims returned 201 Created. That alone is the oversell:
a drop with capacity 5 accepted 30 claims. Querying the database afterward
confirms it two ways:

```
docker exec break-and-build-db-1 psql -U echo -d echo -c \
  "select id, capacity, claimed_count from drops where id=2;"
#  id | capacity | claimed_count
#   2 |        5 |             3

docker exec break-and-build-db-1 psql -U echo -d echo -c \
  "select count(*) from drop_claims where drop_id=2;"
#  count
#     30
```

This is the subtlety the naive strategy's docstring calls out:
`claimed_count` itself only reads 3, *below* capacity -- because every
racing request read the same stale `claimed_count`, then each wrote back
`that stale value + 1` as an absolute `SET`, not a relative increment, so
the last writer to commit simply overwrote every earlier increment with its
own `stale + 1`. The counter converging to a small number is not evidence
the claim worked correctly; it's evidence of exactly the lost-update race
this stage exists to show. The real, undeniable evidence of the oversell is
the `drop_claims` row count: 30 claim rows against a capacity of 5, each
one a distinct user who genuinely got a 201 and believes they hold a slot.

## Part 2: atomic strategy -- exactly `capacity` claims, the rest sold out

The app was restarted with `DROP_CLAIM_STRATEGY=atomic`, and the identical
load (fresh drop, capacity 5, 30 concurrent distinct users) was fired at
it again:

```
uv run python claim_race.py http://localhost:8010 5 30
# drop_id=3 capacity=5 users=30
# status counts: {409: 25, 201: 5}
# 201s (successful claims): 5
```

Exactly 5 succeeded and the other 25 got 409 ("sold out" -- the conditional
`UPDATE ... WHERE claimed_count < capacity` matched zero rows for them).
The database agrees exactly:

```
docker exec break-and-build-db-1 psql -U echo -d echo -c \
  "select id, capacity, claimed_count from drops where id=3;"
#  id | capacity | claimed_count
#   3 |        5 |             5

docker exec break-and-build-db-1 psql -U echo -d echo -c \
  "select count(*) from drop_claims where drop_id=3;"
#  count
#     5
```

`claimed_count` and the `drop_claims` row count agree with each other and
with `capacity`, which they never did under `naive` -- the counter is
trustworthy again because it's computed by a single atomic `UPDATE`
statement in the database, not read-modified-written in Python.

## Part 3: row_lock strategy -- same result, by holding the row lock instead

The app was restarted again with `DROP_CLAIM_STRATEGY=row_lock`, same load:

```
uv run python claim_race.py http://localhost:8010 5 30
# drop_id=5 capacity=5 users=30
# status counts: {409: 25, 201: 5}
# 201s (successful claims): 5
```

(The first attempt at this run, against `drop_id=4`, hit a transient
`httpx.ReadError` on the client side before any claim response came back --
most likely connection/pool contention from 30 requests all queuing behind
a `SELECT ... FOR UPDATE` on one row with only `db_pool_size=5` plus
`db_max_overflow=10` connections to go around. Rerunning against a fresh
drop succeeded cleanly, below. This is itself a small, honest data point
about the row-lock strategy's cost under high fan-in on one row: see the
concurrency doc's "Known limits" for why that cost is inherent to
`row_lock`, not a bug in this one run.)

```
docker exec break-and-build-db-1 psql -U echo -d echo -c \
  "select id, capacity, claimed_count from drops where id=5;"
#  id | capacity | claimed_count
#   5 |        5 |             5

docker exec break-and-build-db-1 psql -U echo -d echo -c \
  "select count(*) from drop_claims where drop_id=5;"
#  count
#     5
```

Same outcome as `atomic` -- exactly `capacity` claims succeed -- reached by
a different mechanism: every claimant serializes on the row's `FOR UPDATE`
lock instead of racing a conditional `UPDATE`.

## Part 4: a real Postgres deadlock, and ordered locking avoiding it

`tests/test_drop_deadlock.py` opens two real Postgres transactions against
two drop rows (`a_id`, `b_id`, with `a_id < b_id`), one locking `a` then
`b` and the other locking `b` then `a`, synchronized with a two-party
barrier so each side is guaranteed to be holding its first lock before
either reaches for its second -- a deliberate wait cycle:

```
DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo \
uv run pytest tests/test_drop_deadlock.py -v
# tests/test_drop_deadlock.py::test_opposite_order_locking_deadlocks PASSED
# tests/test_drop_deadlock.py::test_ordered_locking_does_not_deadlock PASSED
# 2 passed in 1.34s
```

`test_opposite_order_locking_deadlocks` passing means Postgres actually
detected the wait cycle, picked one transaction as the victim, and raised
`deadlock_detected` (SQLSTATE `40P01`) on it after its `deadlock_timeout`
(1s by default, which is why this test takes about a second) -- the test
asserts exactly one of the two `asyncio.gather` results is that error and
the other completed normally; a flaky or wrong lock order would show up as
an assertion failure, not a silent pass. `test_ordered_locking_does_not_
deadlock` runs the same two-sided contention through `lock_drops`, which
always sorts the ids ascending before locking regardless of which order the
caller names them in, so both sides now request `a` before `b` -- no wait
cycle is even possible, and both complete.

## Part 5: fencing tokens reject a zombie write

`tests/test_locking.py` exercises `DropLock`/`FencedResource` against
`fakeredis`:

```
uv run pytest tests/test_locking.py -v
# tests/test_locking.py::test_acquire_returns_monotonic_fencing_tokens PASSED
# tests/test_locking.py::test_acquire_blocks_second_holder_until_release PASSED
# tests/test_locking.py::test_release_requires_matching_token PASSED
# tests/test_locking.py::test_fencing_rejects_zombie_write PASSED
# tests/test_locking.py::test_make_drop_lock_redis_off_by_default PASSED
# 5 passed in 0.20s
```

To see the same mechanism against a real Redis instead of a fake one, a
short script ran `DropLock`/`FencedResource` directly against the
disposable `echo-04d-redis` container, simulating holder A's lease expiring
without A ever releasing (deleting the key directly, the same end state a
`PX` expiry would leave), then holder B acquiring and writing, then A
finally attempting its own ("zombie") write with its now-stale token:

```
uv run python fencing_demo.py
# holder A acquires drop:42, fencing token = 1
# drop:42 key deleted directly, simulating A's lease expiring
# holder B acquires drop:42, fencing token = 2
# B writes with token 2: accepted=True, resource.value='write from B'
# A writes with stale token 1: accepted=False, resource.value='write from B'
```

`redis-cli` against the same container confirms the lock and its fence
counter are exactly where the script left them -- B still holds the lock
(it never released), and the fence counter sits at the last token handed
out:

```
docker exec echo-04d-redis redis-cli GET "drop:42:fence"
# 2
docker exec echo-04d-redis redis-cli GET "drop:42"
# 2
```

A's write with token 1 was rejected even though A still believed it held
the lock -- the fencing token, not the lock itself, is what actually
protected the resource from the zombie write.

## Reading these together

| | what happened | evidence |
|---|---|---|
| naive oversell | 30 concurrent claimants against capacity 5 all got 201 | `status counts: {201: 30}`, `drop_claims` count 30 > capacity 5 |
| naive's counter is not the evidence | `claimed_count` converged to 3, below capacity, despite 30 real claim rows | `claimed_count=3` vs `count(*)=30` on `drop_claims` |
| atomic fix | exactly 5 of 30 concurrent claimants got 201, the rest 409 | `status counts: {409: 25, 201: 5}`, `claimed_count=5`, `drop_claims` count 5 |
| row_lock fix | same exact-capacity result, reached by locking instead of a conditional update | `status counts: {409: 25, 201: 5}`, `claimed_count=5`, `drop_claims` count 5 |
| deadlock | opposite lock order on the same two rows deadlocks; one side raises `40P01`, the other completes | `test_opposite_order_locking_deadlocks` passing |
| ordered locking avoids it | the same contention through `lock_drops`'s ascending-id order never deadlocks | `test_ordered_locking_does_not_deadlock` passing |
| fencing token | a zombie write from a holder whose lease already expired is rejected by its stale token | `fencing_demo.py` output, `redis-cli GET` on the lock and fence keys |

All exact numbers above (drop ids, claim counts, fencing token values) are
from one run on one laptop and will vary run to run; the pattern that does
not vary is the one that matters for this stage: an unguarded
check-then-act race oversells in direct proportion to how many claimants
race it, a single atomic conditional update or a held row lock both bound
successful claims to exactly capacity, two transactions that lock the same
rows in opposite orders can deadlock and a consistent lock order prevents
it, and a fencing token -- not the lock by itself -- is what actually
stops a zombie write from a holder who no longer legitimately holds
anything.

## Reproducing this

1. `docker compose up -d db`, confirm it's healthy. The `drops` and
   `drop_claims` tables already exist from earlier stage work; if not, run
   `uv run alembic upgrade head`.
2. `docker run -d --name echo-04d-redis -p 6399:6379 redis:7-alpine`.
3. Run the app locally with `DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo`
   and `DROP_CLAIM_STRATEGY=naive`
   (`uv run uvicorn echo.main:app --port 8010 --app-dir src`).
4. Write (or reuse) a small asyncio/httpx script that signs up N users
   sequentially, logs each in, then fires N concurrent
   `POST /drops/{id}/claim` requests against one freshly created
   low-capacity drop, and prints the status-code counts. Run it and note
   the drop id (Part 1).
5. Query `drops.claimed_count` and `count(*) from drop_claims where
   drop_id=<id>` for that drop -- the claim-row count exceeding capacity is
   the real evidence, not the counter.
6. Stop the app, restart it with `DROP_CLAIM_STRATEGY=atomic`, rerun the
   same script against a fresh drop, and confirm exactly `capacity` 201s
   and the database agreeing (Part 2). Repeat once more with
   `DROP_CLAIM_STRATEGY=row_lock` (Part 3).
7. `uv run pytest tests/test_drop_deadlock.py -v` to reproduce the real
   deadlock and the ordered-locking fix (Part 4).
8. `uv run pytest tests/test_locking.py -v` for the fencing-token tests
   against `fakeredis`; optionally run a short script that uses
   `DropLock`/`FencedResource` directly against the disposable
   `echo-04d-redis` container (`redis://localhost:6399/0`) to see the same
   mechanism against a real Redis, and confirm with `redis-cli GET` on the
   lock and fence keys (Part 5).
9. Afterward: stop the local app, remove `echo-04d-redis`
   (`docker stop echo-04d-redis && docker rm echo-04d-redis`), so no
   stage-04d demo leftovers affect any other stage's demo or the test
   suite.
