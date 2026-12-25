# Module 4c: Queues and async work (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are grounded in the real stage-04c Echo repo.

This is the queues slice of Module 4. Replicas spread reads across machines, caching removes the read from the database. This stage takes work off the request path a different way: work that does not need to happen synchronously with the request moves into a background worker, reached through a queue. Record from the stage-04c code:

```
git checkout stage-04c-queues
uv sync
docker compose up -d db db-replica
docker run -d --name echo-demo-redis -p 6399:6379 redis:7-alpine
```

Fan-out is enabled with `FANOUT_ENABLED=true` (reuses Redis; default off). The app and a separate worker process both run with it on. The exact run used for every demo below is captured in `docs/stages/stage-04c-findings.md`, and the full reasoning is in `docs/stages/stage-04c-queues.md`.

Run the app and the worker locally so you can watch the worker log directly:

```
DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo \
REDIS_URL=redis://localhost:6399/0 \
FANOUT_ENABLED=true \
uv run uvicorn echo.main:app --port 8010 --app-dir src

DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo \
REDIS_URL=redis://localhost:6399/0 \
FANOUT_ENABLED=true FANOUT_CLAIM_IDLE_MS=2000 FANOUT_MAX_ATTEMPTS=3 \
uv run python -m echo.worker
```

The shortened `FANOUT_CLAIM_IDLE_MS` and `FANOUT_MAX_ATTEMPTS` only make the retry and dead-letter demos finish in seconds; the mechanism is identical at the defaults (30000ms / 5).

Slice target: about 2.25 hours across 4 topics.

---

## 4c.1 Moving work off the request with queues, and building the feed (40 min)

**Goal:** the learner can explain when to move work off the request path, and the difference between fan-out-on-read and fan-out-on-write.

**Cold open:** "The author who just posted does not need their post delivered to a million followers before they get a response. They need a 201. That is the whole idea behind a queue: some work has to happen, but not right now, and not on the request. Let me show you the one piece of work we are going to move, and what it costs to move it."

**Outline**
- Two ways to build a feed. Fan-out-on-read is what Echo has done since stage 01: `GET /feed` joins the follow graph against posts at request time. Simple and always correct, but every read pays for the join, every time.
- Fan-out-on-write flips which side pays. A worker asks "who needs to know about this post" once, at write time, and writes the answer into a precomputed timeline, one Redis sorted set per user. The read becomes a single lookup, no join.
- The tradeoff, named: fan-out-on-write trades write amplification for read simplicity. A post from a user with three followers costs three timeline writes. A post from a user with three million followers costs three million, every time they post, whether or not those followers ever open the app.
- The rule for the queue itself: move work off the request only when the request does not need its result. Fan-out is for a later read, not for the response. Validating the body and saving the image stay synchronous, because the caller needs those.
- The celebrity problem, named not built: for an account with a huge follower count, fan-out-on-write is disproportionately expensive for exactly the posts that matter most. Real systems go hybrid, fan-out-on-write for the many small accounts and fan-out-on-read for the few celebrities. Echo names the threshold and the hybrid answer; its demo traffic never produces a real celebrity.

**On screen / demo steps**
1. Show the two feed paths in the code: `social.py`'s read-time join (the stage-01 feed), and `timeline.py`'s `add_to_timeline` / `read_timeline` (the precomputed sorted set), with `GET /feed` choosing between them on `settings.fanout_enabled`. Show that with fan-out off, the feed is unchanged and every prior test still passes.
2. Trace the write path with fan-out on: `POST /posts` does not touch Redis directly. It writes the post and an `outbox` row in one transaction (hold the why for 4c.4), the worker's relay publishes the job to the `fanout:posts` stream, and the worker fans it into each follower's timeline. Point at `queue.py`, `worker.py`, `timeline.py`.
3. Run Part 1 of `docs/stages/stage-04c-findings.md` live: sign up an author and a follower, follow, and post. Then show the job on the real stream and the member in the follower's timeline, neither of which is a database row:
   - `docker exec echo-demo-redis redis-cli XRANGE fanout:posts - +`
   - `docker exec echo-demo-redis redis-cli ZRANGE timeline:12 0 -1 WITHSCORES`
   - `curl -s -b follower-cookies http://localhost:8010/feed`
4. Say the tradeoff out loud over the demo: that feed read did no join. The join happened once, at write time, in the worker. Open `docs/stages/stage-04c-queues.md` to the celebrity section and read the hybrid answer.

**Takeaway:** a queue moves work that must happen but not synchronously off the request path. Fan-out-on-read pays per read with a join; fan-out-on-write pays per write to precompute each reader's timeline, trading write amplification for a flat, cheap read. Pick by read/write ratio and bounded audience; the unbounded audience is the celebrity case, answered with a hybrid.

**Quick checks**
- Recall: in fan-out-on-write, when and where does the follow-graph join happen?
- Why: why does a post from a celebrity cost so much more under fan-out-on-write than under fan-out-on-read?
- Diagnose: your `POST /posts` latency climbs with the author's follower count. Which fan-out pattern are you on, and what is the hybrid fix?

---

## 4c.2 Making message handling safe to retry (35 min)

**Goal:** the learner can explain at-least-once delivery and design an idempotent handler, and knows why ordering is a separate, hard problem.

**Cold open:** "The queue promises your job will be delivered. It does not promise it will be delivered exactly once. Under normal operation, not just in some rare edge case, the same job will sometimes be handled twice. If your handler is not ready for that, you get a visible bug. Here is how we make it not matter."

**Outline**
- Exactly-once, in order, is the easy mental model and the hard thing to build under failure. Redis Streams consumer groups give at-least-once instead: a message that is not acked in time is redelivered.
- The worker only acks after the handler succeeds. A handler that raises, or a crash mid-handler, leaves the message pending and unacked, exactly where `claim_stale` (XAUTOCLAIM) finds it after the idle timeout and hands it to a consumer again. A failed attempt is never silently lost; that is what makes delivery at-least-once rather than at-most-once.
- The price: "processed" and "processed exactly once" are different claims, and the handler has to close the gap. Idempotency is not something the queue gives you; it is a property you design the side effect to have.
- How this handler does it: the fan-out side effect is a `ZADD` of a `(follower_id, post_id)` member at a `post_id` score. A `ZADD` of a member already present at the same score is a no-op, so a redelivery changes nothing.
- Ordering is the other thing at-least-once gives up. A crash-and-retry on job A can land it after job B that was enqueued later. This handler sidesteps needing order by deriving the score from the payload (the post id), not from delivery sequence, so the final timeline depends only on which `ZADD`s happened, not on their order. A handler whose correctness depends on seeing A before B needs its own ordering guarantee, and bolting on strict ordering costs the parallelism that made the queue worth it.

**On screen / demo steps**
1. Show `worker.py`'s `_handle`: the handler runs, and `ack` is called only on success. Show `claim_stale` in `queue.py` (XAUTOCLAIM) as the path that reclaims an unacked message for another attempt.
2. Show the idempotency in `process_fanout_job` / `timeline.py`: the member and score are both derived from the payload, so repeating the `ZADD` is a no-op.
3. Run Part 2 of the findings live: the job from 4c.1 is already consumed and acked. Re-publish the identical payload directly to simulate a redelivery, then show the timeline still has exactly one member even though the stream now shows the message was processed twice:
   - `docker exec echo-demo-redis redis-cli XADD fanout:posts '*' data '{"post_id": 11, "author_id": 11, "created_at": "..."}'`
   - `docker exec echo-demo-redis redis-cli ZCARD timeline:12` (still 1)
   - `docker exec echo-demo-redis redis-cli XLEN fanout:posts` (now 2) and `XPENDING fanout:posts fanout-workers` (0)
4. Name the ordering point over the sorted set: the member sits at the post-id score regardless of which delivery wrote it, so order of delivery does not change the result. Say plainly that this is a property of this handler, not a promise the queue makes.

**Takeaway:** at-least-once delivery means redelivery will happen, so every handler run under it must be idempotent to its own redelivery. Design the side effect to be safe to repeat rather than trying to force exactly-once. Ordering is a separate guarantee the queue does not give; this handler avoids needing it by deriving its state from the payload.

**Quick checks**
- Recall: what does at-least-once delivery guarantee, and what does it not guarantee?
- Why: why is making the `ZADD` member and score both come from the payload what makes reprocessing safe?
- Diagnose: after a worker restart, some feeds show a post twice. What property did the handler lack?

---

## 4c.3 When the queue backs up, or one bad message blocks the rest (30 min)

**Goal:** the learner can explain head-of-line blocking and bound it with a dead-letter queue.

**Cold open:** "At-least-once plus unlimited retries has its own failure. A message whose handler can never succeed gets retried forever. And in a system that reclaims in order, that one bad message does not just waste work, it can sit in front of every message behind it. Let me show you the poison message, and the bound that contains it."

**Outline**
- A poison message is one whose handler will never succeed no matter how many times it is retried: an unparseable payload, a reference to something that will never exist. With unbounded retries it is retried forever.
- Head-of-line blocking makes it worse. `claim_stale`'s XAUTOCLAIM reclaims pending entries in stream order, so a poison message stuck unacked at the front of the pending list sits in front of every later message's retry path.
- One precise qualifier: it does not block a later message's first delivery. `read_group` reads fresh, never-delivered entries independently of the pending list, so a good message enqueued after the poison one is still delivered immediately. What the poison blocks is specifically the reclaim path.
- The fix is a dead-letter queue: a bound on retries, and somewhere for a message to go once it exceeds the bound. The worker checks the delivery count (XPENDING's times_delivered) before running the handler; once it exceeds `fanout_max_attempts`, the message is moved to a separate dead-letter stream with its reason, and acked off the main stream. The ack is what actually clears the head-of-line block, because acking is what removes it from the pending list.
- A dead-lettered message is not retried automatically. It waits on its own stream for a human or a repair job to inspect. An unbounded silent failure became a bounded, inspectable one.

**On screen / demo steps**
1. Show `_handle`'s delivery-count check in `worker.py` and `get_delivery_count` / `dead_letter` in `queue.py`: the count comes from XPENDING, and dead-lettering is an XADD to the `:dead` stream plus an XACK off the main stream.
2. Run Part 3 of the findings live. Enqueue a payload missing `author_id` (the handler does `payload["author_id"]` and raises every time), then create a real valid post right after it:
   - `docker exec echo-demo-redis redis-cli XADD fanout:posts '*' data '{"post_id": 999999}'`
   - `curl -s -b author2-cookies -X POST http://localhost:8010/posts -F "body=good message after poison"`
3. Watch the worker log show three failed deliveries then a dead-letter on the fourth (one past `FANOUT_MAX_ATTEMPTS=3`), and show the dead-letter stream and the now-empty pending list:
   - `docker exec echo-demo-redis redis-cli XRANGE fanout:posts:dead - +`
   - `docker exec echo-demo-redis redis-cli XPENDING fanout:posts fanout-workers` (back to 0)
4. Show the good message was never stuck behind the poison one: its follower saw it immediately.
   - `docker exec echo-demo-redis redis-cli ZRANGE timeline:14 0 -1 WITHSCORES`
   - `curl -s -b follower2-cookies http://localhost:8010/feed`

**Takeaway:** a poison message retried forever wastes work and, in an in-order reclaim system like Streams, can block every later retry behind it. A dead-letter queue bounds retries and gives failures somewhere to go, and acking the message off the main stream is what clears the head-of-line block. Fresh first delivery is independent of the pending list, so only the reclaim path was ever at risk.

**Quick checks**
- Recall: what is a poison message, and what is head-of-line blocking?
- Why: why is acking the dead-lettered message, not just copying it to the dead-letter stream, what clears the block?
- Diagnose: one malformed job is logged failing every few seconds and some retries seem stalled, but brand-new jobs still go through. What is happening, and what bounds it?

---

## 4c.4 Keeping the database and the queue from drifting apart (30 min)

**Goal:** the learner can explain the dual-write problem and solve it with a transactional outbox.

**Cold open:** "Writing the post to Postgres and enqueuing the fan-out job to Redis look like one action. They are two, against two systems, with no shared transaction. There is always a crash window where one happened and the other did not. Here is the pattern that closes that window."

**Outline**
- The dual-write problem: "save the post" and "tell the fan-out system" are two separate operations against two separate systems. There is no atomic way to make both happen or neither, so there is always a crash window: a post with no job ever enqueued (silently missing from every timeline), or a job for a post that never committed.
- The transactional outbox closes it. Instead of writing to Redis directly, `create_post` writes a row into an `outbox` table in the same database transaction as the post. Postgres commits both or neither; there is no window where one exists without the other, because it is one commit.
- A separate relay is the only thing that publishes to Redis. `worker.relay_outbox`, run every pass of the loop, selects unsent rows (`sent_at IS NULL`), XADDs each, then marks it sent.
- The relay is deliberately at-least-once, not exactly-once: it publishes before marking sent. If it dies between those steps the row is still unsent and a later pass republishes it, a harmless duplicate because the consumer is already idempotent from 4c.2. Marking sent before publishing would risk losing the event outright, exactly what the outbox exists to prevent.
- Between the outbox and the idempotent consumer the problem is closed at both ends: the database write and the queue write can never drift apart, and a duplicate on the queue side is absorbed rather than causing damage. The general rule: two writes that must commit together belong in one database transaction, and the outbox is the answer whenever the other system is not transactional with the database.

**On screen / demo steps**
1. Show `create_post` in `posts.py`: it flushes to get the post id, adds the `Outbox` row (`models.py`), and commits once, so the post and the outbox row are in the same transaction. Show that nothing in the request path calls `enqueue` directly.
2. Show `relay_outbox` in `worker.py`: it selects `sent_at IS NULL`, publishes, then sets `sent_at`, in that order, and explain why that order is the safe one.
3. Run Part 4 of the findings live: create a post and query the outbox immediately to catch the row before the relay runs, then again a couple of seconds later to see `sent_at` go from null to set:
   - `curl -s -b author-cookies -X POST http://localhost:8010/posts -F "body=outbox timing demo"`
   - `docker exec break-and-build-db-1 psql -U echo -d echo -c "select id, topic, sent_at from outbox where (payload->>'post_id')::int = 13;"` (sent_at null, then set after the next relay pass)
4. Point at `tests/test_outbox.py`'s rollback test (post and outbox roll back together) and `test_relay_publishes_unsent_outbox_rows_once` (a sent row is never republished) as the pinned-down version of the live demo.

**Takeaway:** the dual-write problem is that two systems have no shared transaction, so there is always a crash window between them. The transactional outbox puts the event in the same database transaction as the write, and an at-least-once relay publishes it, with an idempotent consumer absorbing any duplicate. Two writes that must commit together belong in one transaction.

**Quick checks**
- Recall: what two writes does `POST /posts` need to keep from drifting apart, and where does the outbox row get written?
- Why: why does the relay publish before marking the row sent, instead of after?
- Diagnose: some posts exist in the database but never reach any follower's timeline, with no errors logged. What pattern is missing from the write path?

---

## Module 4c consolidation quiz (end of slice)

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. Fan-out-on-read does the follow-graph join at ____ time; fan-out-on-write does it at ____ time and stores the result in a per-user ____ .
2. Fan-out-on-write trades write ____ for read ____ .
3. You move work off the request path only when the request does not need its ____ .
4. Redis Streams consumer groups give ____ -once delivery, which means a message can be ____ more than once.
5. A handler run under at-least-once delivery must be ____ to its own redelivery; this handler achieves that by deriving the `ZADD` member and score from the ____ .
6. A poison message is one whose handler ____ ; head-of-line blocking is when it sits in front of every later message's ____ path.
7. A dead-letter queue bounds ____ and gives a failed message somewhere to go; the ____ off the main stream is what clears the head-of-line block.
8. The dual-write problem is two writes to two systems with no shared ____ ; the outbox fixes it by writing the event in the same database ____ as the write, and the relay publishes ____ marking the row sent.
9. Scenario: after a worker restart, some followers see the same post twice in their feed. Name the delivery guarantee that caused it, the handler property that was missing, and how you would fix the handler.
10. Scenario: posts are committing to the database fine, but a fraction of them never appear in any follower's timeline and nothing is logged. Name the problem, the pattern that solves it, and explain why the relay must publish before marking the outbox row sent.
