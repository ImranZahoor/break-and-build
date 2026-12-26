# Module 4d: Concurrency and the Drops race (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are grounded in the real stage-04d Echo repo.

This is the concurrency slice of Module 4, and it pays off a debt. Since stage 01 the Drops claim endpoint has been a deliberately naive check-then-act, raced on purpose and left unfixed through every stage so far. This module finally fixes it, and uses the fix to teach the whole concurrency-control toolkit. Record from the stage-04d code:

```
git checkout stage-04d-concurrency
uv sync
docker compose up -d db
docker run -d --name echo-04d-redis -p 6399:6379 redis:7-alpine
```

The oversell fix is pluggable and default naive, so the break stays recordable. `DROP_CLAIM_STRATEGY` selects `naive` (the default raced check-then-act), `row_lock`, or `atomic`. It is read from the environment on process start, so you flip strategies by restarting the app, no code change. The distributed lock in `src/echo/locking.py` is default off (`DROP_LOCK_ENABLED`) and is a standalone teaching helper, not wired into the claim path.

Run the app locally so you can restart it between strategies:

```
DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo \
DROP_CLAIM_STRATEGY=naive \
uv run uvicorn echo.main:app --port 8010 --app-dir src
```

Concurrency is driven by a small asyncio/httpx script that signs up N users, logs each in, then fires N concurrent `POST /drops/{id}/claim` at one fresh low-capacity drop and prints the status counts. The exact captured run is in `docs/stages/stage-04d-findings.md`; the full reasoning is in `docs/stages/stage-04d-concurrency.md`.

Slice target: about 2.1 hours across 4 topics.

---

## 4d.1 Two people, one last seat: racing for the same data (35 min)

**Goal:** the learner can explain the check-then-act race and recognise lost updates, double-booking, and TOCTOU.

**Cold open:** "This claim endpoint has looked correct since the first week of the course, and it has been broken the whole time. It works perfectly when one person claims at a time. Put two people on the last seat at the same instant and they both get it. Let me show you the bug that has been hiding in plain sight."

**Outline**
- The naive claim is check-then-act: read `claimed_count`, compare it to `capacity`, then insert a claim and increment. Correct with one claimant at a time; wrong the moment two run at once.
- The race: two requests both read the same stale `claimed_count`, both pass the capacity check, and both insert. Nothing in between stopped them. This is a lost update, and for a limited resource it is double-booking or oversell.
- TOCTOU, time-of-check to time-of-use: the gap between checking a condition and acting on it is a window where the world can change. The check was true when you looked; it was false by the time you acted.
- A subtlety worth showing on camera: the counter can lie. Because the ORM writes `claimed_count` as an absolute SET of its stale-read-plus-one, the last writer overwrites the others, so the counter converges to a small number even while far more claim rows were really inserted. The honest evidence of oversell is the claim-row count, not the counter.

**On screen / demo steps**
1. Show the naive claim in `src/echo/drops_service.py` (the `naive` branch) and read its docstring: raced on purpose, fixed in this stage. Point at the three steps: read count, compare, insert and increment.
2. Run the race live under `DROP_CLAIM_STRATEGY=naive`: a capacity-5 drop, 30 concurrent distinct users.
   - `uv run python claim_race.py http://localhost:8010 5 30` and show `status counts: {201: 30}`. Thirty claims, all 201, against capacity 5.
3. Show the two-way database evidence, and make the counter-lies point explicitly:
   - `docker exec break-and-build-db-1 psql -U echo -d echo -c "select id, capacity, claimed_count from drops where id=2;"` shows `claimed_count=3` (below capacity, the lie).
   - `docker exec break-and-build-db-1 psql -U echo -d echo -c "select count(*) from drop_claims where drop_id=2;"` shows `30` (the truth: 30 users each hold a slot that does not exist).
4. Name it over the demo: the counter converging is not success, it is a second lost update on top of the first. Thirty people believe they got the last five seats.

**Takeaway:** check-then-act reads a value, decides on it, and acts, with a window in between where another request can change the value out from under you. Under concurrency that window is a lost update, which for a limited resource is double-booking. Trust the durable side effect, the claim rows, not a read-modify-written counter.

**Quick checks**
- Recall: what are the three steps of the naive check-then-act claim?
- Why: why is the `claimed_count` counter not trustworthy evidence of how many claims really succeeded under the naive strategy?
- Diagnose: your event has 100 seats and sold 140 tickets during a traffic spike, with no errors logged. What class of bug is this?

---

## 4d.2 Ways to stop the race: locks, transactions, and unique keys (40 min)

**Goal:** the learner can apply pessimistic locking, an optimistic atomic update, and a unique constraint, and pick between them.

**Cold open:** "There is more than one way to stop this race, and they are worth knowing all three, because they trade off differently. We will keep all three visible rather than pick one and call it the only fix."

**Outline**
- Pessimistic, hold a lock: `SELECT ... FOR UPDATE` the drop row before you check it. Every other claimant blocks on that lock until you commit, so the check-then-act runs alone. Simple to reason about, but claimants serialize on one row, which is a throughput cost under heavy fan-in.
- Optimistic, let the database decide atomically: a single conditional `UPDATE drops SET claimed_count = claimed_count + 1 WHERE id = :id AND claimed_count < capacity`. The increment is relative and computed by the database, and the WHERE clause is the capacity check, in one statement. Zero rows updated means sold out. No application-side read-modify-write, so no window.
- Unique keys, let a constraint make the invalid state impossible: the existing `DropClaim` composite primary key `(drop_id, user_id)` is already a live example. It is why the same user claiming twice fails at the database, no matter how the requests race. A unique constraint turns a race into a clean duplicate-key error you catch.
- Why Echo does not add a `CHECK (claimed_count <= capacity)` by default: it would be correct defense in depth, but it would turn the naive teaching break from a silent oversell into a hard database error, so it is discussed, not switched on.
- All three must be behaviorally interchangeable except for safety: same statuses, same errors, a sold-out claimant never leaves a claim row.

**On screen / demo steps**
1. Show the `atomic` branch in `drops_service.py`: the relative conditional `UPDATE`, the `rowcount == 0` means sold out, and that the `DropClaim` insert and the increment commit in one transaction. Point out it is a relative increment, not an absolute set, which is the whole difference from the naive counter.
2. Restart under `DROP_CLAIM_STRATEGY=atomic`, same load, and show the fix:
   - `uv run python claim_race.py http://localhost:8010 5 30` shows `status counts: {409: 25, 201: 5}`.
   - `psql ... select claimed_count from drops ...` is `5`, and `count(*) from drop_claims` is `5`. The counter and the row count now agree with capacity, because the database computed the increment.
3. Show the `row_lock` branch and restart under `DROP_CLAIM_STRATEGY=row_lock`, same load, same exact-capacity result by a different mechanism (serializing on the row lock). Mention the honest cost: the findings doc captured a transient client read error under 30-way fan-in on one row with a small connection pool.
4. Point at the `DropClaim` composite PK in `models.py` as the unique-key method already in the code, and name the `CHECK`-constraint tradeoff.

**Takeaway:** a pessimistic row lock serializes claimants so the check-then-act runs alone; an optimistic atomic conditional update lets the database do the check and the increment in one statement with no window; a unique constraint makes the invalid state impossible and turns a race into a duplicate-key error. Row lock trades throughput for simplicity; atomic keeps concurrency but needs the invariant expressible in one statement.

**Quick checks**
- Recall: what does the atomic strategy's single `UPDATE` statement check and change at once?
- Why: why does holding a `SELECT ... FOR UPDATE` lock make the naive check-then-act safe?
- Diagnose: you need to stop the same user from claiming twice regardless of how requests race. Which of the three tools fits best, and why?

---

## 4d.3 Deadlocks: when two transactions wait on each other forever (25 min)

**Goal:** the learner can explain deadlocks and prevent them with consistent lock ordering.

**Cold open:** "Locks fix the race, but they introduce a new failure of their own. Two transactions, each holding a lock the other one wants, each waiting for the other to let go. Neither ever will. That is a deadlock, and the fix is almost absurdly simple once you see it."

**Outline**
- A deadlock is a wait cycle: transaction 1 holds lock A and wants B, transaction 2 holds B and wants A. Each waits for the other, forever, unless something breaks the cycle.
- Postgres breaks it for you: after `deadlock_timeout` (1 second by default) it detects the cycle, picks a victim, and aborts that transaction with `deadlock_detected`, SQLSTATE `40P01`, so the other can proceed. Nothing hangs forever, but one side's work is thrown away and must be retried.
- Livelock is the cousin: two transactions keep reacting to each other and retrying in lockstep, never making progress, without ever formally deadlocking. Backoff with jitter is the usual answer.
- The fix for deadlock is consistent lock ordering: if every transaction always acquires locks in the same order, say ascending id, a cycle cannot form, because no one ever holds a higher id while waiting for a lower one.

**On screen / demo steps**
1. Explain the wait cycle with two rows A and B, then run the real deadlock:
   - `uv run pytest tests/test_drop_deadlock.py -v` and show both tests passing in about 1.3s.
2. Point out what `test_opposite_order_locking_deadlocks` proves: two transactions lock the same two rows in opposite order, held open with a barrier so the cycle is guaranteed, and Postgres raises `40P01` on exactly one of them while the other completes. The roughly one-second runtime is the `deadlock_timeout` in action.
3. Show `lock_drops` in `drops_service.py`: it always locks the named rows in ascending id order. `test_ordered_locking_does_not_deadlock` runs the same two-sided contention through it and neither side deadlocks, because both reach for the lower id first.

**Takeaway:** a deadlock is a cycle of transactions each holding a lock the other wants. Postgres detects it after a timeout and aborts a victim with SQLSTATE 40P01, so you must be ready to retry. Acquiring locks in a consistent order, like ascending id, makes the cycle impossible in the first place.

**Quick checks**
- Recall: what does Postgres do when it detects a deadlock, and what SQLSTATE does the victim see?
- Why: why does always locking rows in ascending id order prevent a deadlock cycle?
- Diagnose: under load you see occasional `40P01` errors and retried requests. What is happening, and what is the usual structural fix?

---

## 4d.4 Locking across servers, and the late write that clobbers good data (25 min)

**Goal:** the learner understands distributed locks, fencing tokens, and zombie writes, and when a distributed lock is the wrong tool.

**Cold open:** "Everything so far used the database's own locks, which only work because every claim hits the same database. What happens when the thing you need to coordinate is not in one database? You reach for a distributed lock, and you meet a failure that a simple lock cannot prevent on its own: the write that arrives late and clobbers good data."

**Outline**
- A distributed lock coordinates work across separate processes or servers that do not share a transaction: a single-node Redis lock with `SET key token NX PX ttl`, where the first to set the key wins and the lease expires on its own so a dead holder cannot block forever.
- The hazard the lease creates: a holder acquires the lock, then pauses (a GC pause, a slow network), its lease expires, a second holder acquires the same lock and does its work, then the first holder wakes up still believing it holds the lock and writes. That late write is a zombie write, and it clobbers the newer holder's good data.
- The fix is a fencing token: the lock hands out a strictly increasing number with each acquisition, and the protected resource remembers the highest token it has accepted and rejects any write carrying a lower one. The stale holder's token is now behind, so its zombie write is refused. The token, not the lock, is what actually protects the resource.
- The honest caveat: a single-node Redis lock is not a correctness guarantee under failover. If that node fails over or loses the key, a second holder can acquire what looks like the same lock on a new node with no memory of the first, and no fencing discontinuity. This is the Redlock debate, and it is why the database's own row lock or atomic update is the right tool for Echo's claim, which lives in one transactional database. You reach for a distributed lock only to coordinate a resource that is not itself transactional.

**On screen / demo steps**
1. Show `src/echo/locking.py`: `DropLock.acquire` (SET NX PX plus a monotonic fencing token from `INCR`), `release` as an atomic compare-and-del, and `FencedResource.write` which accepts a write only if its token is greater than the highest seen. Note it is default off and deliberately not wired into the claim path.
2. Run the tests: `uv run pytest tests/test_locking.py -v`, five passing, including the monotonic-token and zombie-write tests.
3. Show the zombie write against a real Redis (the `fencing_demo.py` transcript in the findings): holder A acquires with token 1, A's lease expires, holder B acquires with token 2 and writes (accepted), then A writes with its stale token 1 and is rejected, the resource still holding B's value.
   - `docker exec echo-04d-redis redis-cli GET "drop:42:fence"` is `2`, confirming the fence advanced.
4. Say the caveat plainly: this single-node lock is a teaching tool. For Echo's claim the database is already the right coordinator; a distributed lock is for the non-transactional resource across servers, and even then the fencing token is the part that makes it safe.

**Takeaway:** a distributed lock coordinates work across servers that share no transaction, with a lease so a dead holder cannot block forever. That lease allows the zombie write, a late write from a holder whose lease already expired. A monotonic fencing token, enforced by the protected resource, is what rejects it. A single-node lock is not failover-safe, so prefer the database's own locks when the work lives in one transactional database.

**Quick checks**
- Recall: what is a zombie write, and what mechanism rejects it?
- Why: why is the fencing token, rather than the lock itself, what actually protects the resource?
- Diagnose: you protect a shared file with a Redis lock, and occasionally an old process overwrites newer data despite the lock. What is missing, and how would you add it?

---

## Module 4d consolidation quiz (end of slice)

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. Check-then-act reads a value, ____ on it, then ____ , with a window in between where the value can change. Under concurrency this is a ____ update.
2. Under the naive strategy, the trustworthy evidence of oversell is the ____ count, not the `claimed_count` counter, because the ORM writes the counter as an ____ set of a stale read.
3. The pessimistic fix holds a ____ lock on the row; the optimistic fix runs a single conditional ____ with a relative increment; the third fix makes the invalid state impossible with a ____ constraint.
4. The atomic strategy's one statement is `UPDATE ... SET claimed_count = claimed_count + 1 WHERE id = :id AND claimed_count ____ capacity`; zero rows updated means ____ .
5. A deadlock is a ____ cycle; Postgres aborts a victim with SQLSTATE ____ after `deadlock_timeout`.
6. Acquiring locks in a consistent ____ order, such as ascending id, makes a deadlock cycle impossible.
7. A distributed lock uses a ____ so a dead holder cannot block forever; that lease allows a ____ write from a holder whose lease expired.
8. A monotonic ____ token, enforced by the protected resource rejecting any lower one, is what stops the zombie write; a single-node Redis lock is not ____ -safe.
9. Scenario: a flash sale with 100 units sells 160 under load with no errors. Name the bug class, name two different fixes, and explain why the stock counter in the database might still read below 100 even though 160 orders exist.
10. Scenario: a worker protects an external, non-transactional file store with a single-node Redis lock, and once in a while an old worker overwrites a newer worker's file despite the lock. Name the failure, explain why the lock alone did not prevent it, and describe the fencing-token fix and where the check must live.
