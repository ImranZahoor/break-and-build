# Echo Stage 04c: Queues and Asynchronous Work Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move slow work off the request path with a queue and a worker, use it to build the feed by fan-out-on-write, make the consumer safe to retry, handle a backed-up queue and poison messages with a dead-letter queue, and keep the database and the queue from drifting apart with a transactional outbox.

**Architecture:** Caching (4b) removes reads from the database. Queues remove work from the request. We add a Redis Streams queue and a worker process. When a post is created, instead of every reader assembling the feed at read time (fan-out-on-read, the baseline since stage 01), the worker fans the new post out to each follower's precomputed timeline (fan-out-on-write), so the read is a cheap lookup. Fan-out is pluggable and defaults to off, so the existing read-time feed is unchanged by default. Then we make the consumer idempotent and at-least-once so a redelivered job does not double-apply, add a dead-letter queue so a poison message does not block the stream, and add a transactional outbox so the post write and the fan-out enqueue cannot half-happen (the dual-write problem).

**Tech Stack:** Stage 04b stack. Redis Streams (already have Redis) for the queue with a consumer group. A worker entrypoint runnable via docker compose. No new third-party dependency beyond the existing redis client.

**Spec:** `docs/2026-12-07-practical-system-design-course-design.md` (Module 4, topics 4c.1 through 4c.4). Builds on tag `stage-04b-caching`.

## Global Constraints

- Build on `stage-04b-caching`. This stage is queues and async work only. Do NOT add sharding or the Drops race fix (4d fixes the Drops race).
- Preserve every prior assumption and backend (naive Drops race, pluggable sessions/media/cache, replicas/read-your-writes, statement timeout, horizontal profile).
- **Fan-out-on-write is pluggable and defaults to OFF.** With it off, the feed is the existing read-time query and every prior test passes. The queue, the worker, and precomputed timelines are opt-in.
- The queue worker is a separate process; the request path only enqueues (fast), never does the slow work inline when the queue is enabled.
- Local only via docker compose. Python 3.12 via uv.
- Commit style (hard requirement): short, plain, human subjects (lowercase). NO `Co-Authored-By`. NO "Generated with Claude"/"created by Claude". No fluff, no scare quotes, no em-dashes or en-dashes, in commit messages AND in doc prose.
- Ends on git tag `stage-04c-queues` (created by the controller after the final review, not inside a task).

## Review Focus

- **Default-off preserves behavior.** With fan-out off, the feed is the read-time query and all prior tests pass. *(Task 1)*
- **The consumer is idempotent.** A redelivered fan-out job must not insert the same post into a timeline twice. A test must prove re-processing the same message is a no-op. *(Task 2)*
- **A poison message does not block the queue.** A message that always fails is moved to the dead-letter queue after a bounded number of attempts; later messages still process. *(Task 3)*
- **The outbox prevents drift.** If the post is committed, the fan-out event is eventually published; if the transaction rolls back, no event is published. A test must prove the event is written in the same transaction as the post. *(Task 4)*

---

## File Structure

- `src/echo/config.py` for the queue/fan-out settings.
- `src/echo/queue.py` (new) for the Redis Streams producer/consumer helpers (enqueue, consumer group read, ack, dead-letter).
- `src/echo/worker.py` (new) the worker entrypoint that consumes fan-out jobs.
- `src/echo/timeline.py` (new) the precomputed per-user timeline store (Redis sorted set, capped) and the fan-out logic.
- `src/echo/models.py` for the outbox table.
- `src/echo/routers/posts.py` / `social.py` where a post enqueues fan-out and the feed reads the timeline when enabled.
- `docker-compose.yml` for the worker service.
- `tests/test_queue.py`, `tests/test_fanout.py`, `tests/test_outbox.py`.
- `docs/stages/stage-04c-queues.md`, `docs/stages/stage-04c-findings.md`, `README.md`.

---

## Task 1: A queue, a worker, and fan-out-on-write for the feed

**Files:**
- Create: `src/echo/queue.py`, `src/echo/worker.py`, `src/echo/timeline.py`; Modify: `src/echo/config.py`, `src/echo/main.py`, `src/echo/routers/posts.py`, `src/echo/routers/social.py`, `docker-compose.yml`
- Test: `tests/test_fanout.py`

**Interfaces:**
- Consumes: the existing Redis wiring, `Follow`/`Post` models, the feed read in `social.py`.
- Produces:
  - `Settings` gains `fanout_enabled: bool = False` (and a timeline cap, e.g. `timeline_max_len: int = 800`). Default off.
  - `queue.py`: `enqueue(stream, payload)` (XADD) and a consumer-group reader with ack.
  - `timeline.py`: `add_to_timeline(user_id, post_id, score)` (capped sorted set) and `read_timeline(user_id, limit, cursor)`.
  - A `fanout` job: on `POST /posts`, if fanout is enabled, enqueue a job `{post_id, author_id}`; the worker reads it, looks up the author's followers, and adds the post to each follower's timeline. (For this stage, fan out to current followers; backfill-on-new-follow is noted as out of scope.)
  - `worker.py`: an entrypoint that consumes the fanout stream and applies the timeline writes; add a `worker` service to compose.
  - `GET /feed`: when fanout is enabled, read from the caller's precomputed timeline; when off, the existing read-time query. Writes always go to the primary.

- [ ] **Step 1: Write the failing tests** — `tests/test_fanout.py`

```python
async def test_fanout_enabled_writes_post_to_follower_timeline():
    # with fanout on, processing a post's fanout job adds it to each follower's timeline
    ...
async def test_feed_reads_timeline_when_fanout_enabled():
    # feed returns posts from the precomputed timeline
    ...
async def test_fanout_disabled_uses_read_time_feed():
    # default: feed is the read-time query, timeline untouched
    ...
```

- [ ] **Step 2: Run to verify they fail** — FAIL.
- [ ] **Step 3: Implement** the queue, timeline, worker, settings, enqueue-on-post, and timeline-backed feed. Preserve default-off read-time feed. Use fakeredis for tests where possible.
- [ ] **Step 4: Run to verify they pass**, then the full suite (default-off keeps every existing test green).
- [ ] **Step 5: Commit** — `git commit -m "add fanout on write feed via a redis stream worker"`

---

## Task 2: An idempotent, at-least-once consumer

**Files:**
- Modify: `src/echo/queue.py`, `src/echo/timeline.py` (or worker)
- Test: `tests/test_queue.py`

**Interfaces:**
- Produces: at-least-once delivery (the consumer acks only after success, so a crash before ack redelivers) and idempotent application (re-processing the same message id, or re-adding the same post to the same timeline, is a no-op). A sorted set add of the same member is naturally idempotent; also guard against double side-effects with a processed-message marker if needed.

- [ ] **Step 1: Write the failing test** — `tests/test_queue.py`

```python
async def test_reprocessing_same_message_is_idempotent():
    # applying the same fanout message twice leaves the timeline identical (no duplicate)
    ...
async def test_message_redelivered_until_acked():
    # a message not acked (simulated failure) is available for redelivery
    ...
```

- [ ] **Step 2: Run to verify they fail** — FAIL.
- [ ] **Step 3: Implement** ack-after-success and idempotent application.
- [ ] **Step 4: Run to verify they pass**, then the full suite.
- [ ] **Step 5: Commit** — `git commit -m "make fanout consumer idempotent and at least once"`

---

## Task 3: A dead-letter queue for poison messages

**Files:**
- Modify: `src/echo/queue.py`, `src/echo/worker.py`
- Test: `tests/test_dlq.py`

**Interfaces:**
- Produces: per-message attempt tracking; a message that fails more than `max_attempts` times is moved to a dead-letter stream and acked off the main stream, so it does not block later messages (head-of-line blocking). Later messages continue to process.

- [ ] **Step 1: Write the failing test** — `tests/test_dlq.py`

```python
async def test_poison_message_goes_to_dlq_after_max_attempts():
    # a message whose handler always raises lands in the DLQ after max_attempts, and is off the main stream
    ...
async def test_poison_message_does_not_block_following_messages():
    # a good message after a poison one still gets processed
    ...
```

- [ ] **Step 2: Run to verify they fail** — FAIL.
- [ ] **Step 3: Implement** attempt tracking and dead-lettering.
- [ ] **Step 4: Run to verify they pass**, then the full suite.
- [ ] **Step 5: Commit** — `git commit -m "add dead letter queue for poison messages"`

---

## Task 4: A transactional outbox so the database and the queue do not drift

**Files:**
- Modify: `src/echo/models.py` (outbox table), `alembic` migration, `src/echo/routers/posts.py` (write outbox in the post transaction), `src/echo/worker.py` (relay outbox to the stream)
- Test: `tests/test_outbox.py`

**Interfaces:**
- Produces: an `outbox` table. On `POST /posts` with fanout enabled, the fanout event is inserted into the outbox in the SAME transaction as the post (so they commit or roll back together). A relay (in the worker, polling the outbox) publishes unsent outbox rows to the stream and marks them sent. This removes the dual-write problem (writing to the database and the queue as two separate operations, where one can fail).

- [ ] **Step 1: Write the failing tests** — `tests/test_outbox.py`

```python
async def test_post_and_outbox_commit_together():
    # creating a post writes an outbox row in the same transaction; both present after commit
    ...
async def test_rolled_back_post_leaves_no_outbox_row():
    # if the post transaction rolls back, no outbox event remains
    ...
async def test_relay_publishes_unsent_outbox_rows_once():
    # the relay publishes an unsent row to the stream and marks it sent (not re-published)
    ...
```

- [ ] **Step 2: Run to verify they fail** — FAIL.
- [ ] **Step 3: Implement** the outbox table, in-transaction write, and the relay. Update the post path to write the outbox instead of enqueueing directly when the outbox is used.
- [ ] **Step 4: Run to verify they pass**, then the full suite.
- [ ] **Step 5: Commit** — `git commit -m "add transactional outbox for fanout events"`

---

## Task 5: Demonstrate the queue and its failures, write the stage docs

**Files:**
- Create: `docs/stages/stage-04c-queues.md`, `docs/stages/stage-04c-findings.md`
- Modify: `README.md`

**Interfaces:** none (demonstration + documentation).

- [ ] **Step 1: Demonstrate**, best-effort and documented: with fanout on, create a post and show it appears in a follower's precomputed timeline via the worker (the read is a timeline lookup, not a join). Show idempotency (reprocessing a message does not duplicate). Show a poison message going to the DLQ while later messages still process. Show the outbox: a post and its event commit together, and the relay publishes it once. Capture commands and output; numbers illustrative.
- [ ] **Step 2: Write `docs/stages/stage-04c-findings.md`** — the fan-out, idempotency, DLQ, and outbox demonstrations, numbers illustrative.
- [ ] **Step 3: Write `docs/stages/stage-04c-queues.md`** — moving work off the request; fan-out-on-write vs fan-out-on-read and the tradeoff (write amplification, and the celebrity fan-out problem where a user with millions of followers makes fan-out-on-write too expensive, so real systems go hybrid); at-least-once and idempotency and why ordering is hard; the dead-letter queue and head-of-line blocking; the dual-write problem and the transactional outbox; and the decision rules.
- [ ] **Step 4: Extend `README.md`** stage map with stage 04c, then confirm the full suite is green and commit — `git commit -m "stage-04c queues findings and docs"`

---

## Self-Review

**1. Spec coverage.** Implements Module 4 4c.1 (queue + fan-out-on-write vs read, Task 1), 4c.2 (idempotency + at-least-once + ordering, Task 2), 4c.3 (dead-letter + head-of-line + poison, Task 3), 4c.4 (dual-write + outbox, Task 4), with the demonstrations and the celebrity fan-out discussion in Task 5.

**2. Step scan.** Code steps name files, settings, and the queue/timeline/outbox interfaces; the demonstration is explicitly best-effort and documented. Test steps name the behavior asserted.

**3. Type consistency.** `enqueue`/consumer, `add_to_timeline`/`read_timeline`, the outbox table, and `fanout_enabled` are defined once and reused across tasks.

**4. Review Focus.** Default-off (Task 1), idempotency (Task 2), poison-does-not-block (Task 3), outbox-commits-together (Task 4) each have tests.

**5. Proportion.** Five tasks for a four-beat queues stage (the outbox is its own task because it crosses the models/migration/worker boundary). Interfaces and test intents, not implementations.
