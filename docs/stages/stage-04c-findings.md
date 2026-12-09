# Stage 04c findings: fan-out, idempotency, the dead-letter queue, and the outbox

This is the raw material for the Module 4c lesson: a real Redis Streams
queue and worker, run against the real app, the real Postgres from
`docker compose up -d db db-replica`, and a disposable Redis container,
with the worker's own log and direct `redis-cli`/`psql` inspection used
to see what actually happened rather than inferring it from the app's
responses alone. Numbers below (ids, millisecond gaps, delivery counts)
are from one real run on this machine and are illustrative; the shape
and the mechanism are the reproducible part.

## Setup

Postgres and its replica were already running. The app and the worker
both ran locally (`uv run uvicorn` / `uv run python -m echo.worker`),
not the compose `app`/`worker` services, so their logs were easy to
watch directly, against the dockerized Postgres on `localhost:5442` and
a disposable Redis container:

```
docker run -d --name echo-demo-redis -p 6399:6379 redis:7-alpine

DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo \
REDIS_URL=redis://localhost:6399/0 \
FANOUT_ENABLED=true \
uv run uvicorn echo.main:app --port 8010 --app-dir src

DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo \
REDIS_URL=redis://localhost:6399/0 \
FANOUT_ENABLED=true \
FANOUT_CLAIM_IDLE_MS=2000 \
FANOUT_MAX_ATTEMPTS=3 \
uv run python -m echo.worker
```

`FANOUT_CLAIM_IDLE_MS=2000` and `FANOUT_MAX_ATTEMPTS=3` are shortened
from the defaults (30000ms / 5) purely so the dead-letter demo in Part 3
finishes in seconds instead of minutes; the mechanism is identical at
any value. The alembic migrations (including `0002_outbox`) were
already applied against this database from earlier stage work, so the
`outbox` table already existed.

## Part 1: fan-out-on-write reaches a follower's precomputed timeline

A fresh author and follower were created through the running app
(`POST /auth/signup`, `POST /auth/login`), the follower followed the
author (`POST /users/{author_id}/follow`), then the author posted:

```
curl -s -b author-cookies -X POST http://localhost:8010/posts \
  -F "body=hello from stage 04c fanout demo"
# {"id":11,"body":"hello from stage 04c fanout demo","image_url":null,"like_count":0}
```

Querying the outbox table right after that request returned the row
already marked sent -- the worker's relay pass had already run by the
time the query landed (see Part 4 for the commit-then-relay sequence
isolated on its own):

```
id | topic        | payload                                              | sent_at
 1 | fanout:posts | {"post_id": 11, "author_id": 11, "created_at": ...}  | 2026-12-09 10:10:27.579104
```

The job landed on the real Redis stream:

```
docker exec echo-demo-redis redis-cli XRANGE fanout:posts - +
# 1796811027578-0
# data {"post_id": 11, "author_id": 11, "created_at": "2026-12-09T10:10:27.552352"}
```

and the worker fanned it into the follower's precomputed timeline -- a
Redis sorted set, not a database row:

```
docker exec echo-demo-redis redis-cli ZRANGE timeline:12 0 -1 WITHSCORES
# 11
# 11
```

`GET /feed` for the follower was served from that timeline, not from
the follow-graph join `social.py` has used since stage 01:

```
curl -s -b follower-cookies http://localhost:8010/feed
# [{"id":11,"author_id":11,"body":"hello from stage 04c fanout demo","image_url":null}]
```

The post the author just wrote reached a different user's feed read
with the worker doing the join once, at write time, instead of the
request doing it at read time.

## Part 2: idempotency, reprocessing does not duplicate

The job above had already been consumed and acked. To show what a
redelivery of the same message looks like -- the thing at-least-once
delivery guarantees can happen, whether from a crash between handling
and acking or (as simulated here directly) a duplicate publish -- the
exact same payload was `XADD`ed onto the stream a second time:

```
docker exec echo-demo-redis redis-cli XADD fanout:posts '*' data \
  '{"post_id": 11, "author_id": 11, "created_at": "2026-12-09T10:10:27.552352"}'
```

Before the reprocessing, the follower's timeline held one member:

```
docker exec echo-demo-redis redis-cli ZCARD timeline:12
# 1
```

After the worker picked up and processed the redelivered message:

```
docker exec echo-demo-redis redis-cli ZCARD timeline:12
# 1
docker exec echo-demo-redis redis-cli ZRANGE timeline:12 0 -1 WITHSCORES
# 11
# 11
```

still one member. The main stream now shows two delivered-and-acked
entries, confirming the worker really did process the message twice
rather than skipping it:

```
docker exec echo-demo-redis redis-cli XLEN fanout:posts
# 2
docker exec echo-demo-redis redis-cli XPENDING fanout:posts fanout-workers
# 0
```

`process_fanout_job`'s `ZADD` of the same `(follower, post_id)` member
and score is a no-op on a repeat, so the second delivery changed
nothing -- reprocessing is safe, not just retried.

## Part 3: a poison message goes to the dead-letter queue without blocking the message behind it

A payload missing `author_id` was enqueued directly (`process_fanout_job`
does `payload["author_id"]` and raises `KeyError` on it, every time, no
matter how many times it's retried):

```
docker exec echo-demo-redis redis-cli XADD fanout:posts '*' data '{"post_id": 999999}'
```

A real, valid post from a second author/follower pair was created
through the app immediately afterward:

```
curl -s -b author2-cookies -X POST http://localhost:8010/posts -F "body=good message after poison"
# {"id":12,"body":"good message after poison","image_url":null,"like_count":0}
```

The worker's log over the next several seconds shows exactly the
expected shape: three failed deliveries of the poison message (logged
at delivery 1, then again after each `claim_stale` reclaim), then
dead-lettered on the fourth delivery, one past `FANOUT_MAX_ATTEMPTS=3`:

```
ERROR:__main__:fanout job failed, payload={'post_id': 999999}
ERROR:__main__:fanout job failed, payload={'post_id': 999999}
ERROR:__main__:fanout job failed, payload={'post_id': 999999}
ERROR:__main__:fanout job exceeded max_attempts=3 (delivered 4 times), dead-lettering, payload={'post_id': 999999}
```

The dead-letter stream holds the original payload plus the reason:

```
docker exec echo-demo-redis redis-cli XRANGE fanout:posts:dead - +
# data {"post_id": 999999}
# reason exceeded max_attempts=3
```

and the main stream's pending list is empty again -- the poison message
was acked off once dead-lettered, so nothing is left for `claim_stale`
to keep handing back out:

```
docker exec echo-demo-redis redis-cli XPENDING fanout:posts fanout-workers
# 0
```

Meanwhile the good message, enqueued after the poison one, was not
stuck behind it. `read_group`'s fresh-read ("`>`") path is independent
of the group's pending-entries list, where the still-retrying poison
message sat for those few seconds, so the good message's follower saw
it right away:

```
docker exec echo-demo-redis redis-cli ZRANGE timeline:14 0 -1 WITHSCORES
# 12
# 12
curl -s -b follower2-cookies http://localhost:8010/feed
# [{"id":12,"author_id":13,"body":"good message after poison","image_url":null}]
```

No head-of-line blocking: the poison message's retries and eventual
dead-lettering happened entirely off to the side of the good message's
delivery.

## Part 4: the outbox, commit together then the relay publishes once

A fresh post was created and the outbox table queried as fast as
possible afterward, to catch the row before the worker's relay pass had
necessarily run:

```
curl -s -b author-cookies -X POST http://localhost:8010/posts -F "body=outbox timing demo"
# {"id":13,"body":"outbox timing demo","image_url":null,"like_count":0}

docker exec break-and-build-db-1 psql -U echo -d echo -c \
  "select id, topic, payload, sent_at from outbox where (payload->>'post_id')::int = 13;"
#  id |    topic     | payload (post_id 13, author_id 11, created_at ...) | sent_at
#   3 | fanout:posts | ...                                                 | (null)
```

The post and its outbox row were already visible together -- both
committed in the same transaction, so there was never a moment where
one existed without the other. About 1.5 seconds later, after the
worker's next relay pass:

```
docker exec break-and-build-db-1 psql -U echo -d echo -c \
  "select id, topic, payload, sent_at from outbox where (payload->>'post_id')::int = 13;"
#  id |    topic     | payload                                            | sent_at
#   3 | fanout:posts | ...                                                 | 2026-12-09 10:11:39.63758
```

`sent_at` went from null to set, roughly half a second after the post's
own `created_at` timestamp inside the payload (`10:11:39.098125` to
`10:11:39.63758`) -- the gap is the worker's own loop cadence, not a
property of the outbox itself. The row was never published more than
once: `relay_outbox`'s query only ever selects `sent_at IS NULL` rows,
so a row already marked sent is excluded from every later pass (pinned
directly in `tests/test_outbox.py`'s
`test_relay_publishes_unsent_outbox_rows_once`, run against `fakeredis`
without needing a live worker).

## Reading these together

| | what happened | evidence |
|---|---|---|
| fan-out-on-write | a post reached a follower's precomputed timeline through the worker, not a read-time join | `ZRANGE timeline:12`, `GET /feed` |
| idempotency | the same payload delivered twice left the timeline with one member, not two | `ZCARD timeline:12` unchanged across `XLEN` 1 -> 2 |
| dead-letter queue | a poison message was retried exactly `max_attempts` times, then moved off the main stream | worker log, `XRANGE fanout:posts:dead`, `XPENDING` back to 0 |
| head-of-line blocking | a good message enqueued after the poison one was still delivered immediately | `ZRANGE timeline:14`, `GET /feed` for the second follower |
| transactional outbox | a post and its fanout event were visible together immediately, and the relay published and marked it sent exactly once | `psql` on `outbox.sent_at` before/after, `test_outbox.py` |

All exact numbers above (stream ids, timestamps, delivery counts) are
from one run on one laptop and will vary run to run; the pattern that
does not vary is the one that matters for this stage: fan-out moves the
feed's join off the request path, redelivery is always safe because the
handler is idempotent, a message that can never succeed is contained
instead of blocking everything behind it, and a post and its event can
never commit apart from each other.

## Reproducing this

1. `docker compose up -d db db-replica`, confirm both are healthy. Apply
   migrations (`uv run alembic upgrade head`) if the `outbox` table
   doesn't already exist.
2. `docker run -d --name echo-demo-redis -p 6399:6379 redis:7-alpine`.
3. Run the app locally with `FANOUT_ENABLED=true`,
   `DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo`,
   `REDIS_URL=redis://localhost:6399/0`.
4. Run the worker locally (`python -m echo.worker`) with the same
   `DATABASE_URL`/`REDIS_URL`/`FANOUT_ENABLED`, plus a short
   `FANOUT_CLAIM_IDLE_MS` and small `FANOUT_MAX_ATTEMPTS` so the
   dead-letter demo doesn't require a long wait.
5. Sign up an author and a follower, follow, post, and watch the post
   reach the follower's timeline and feed (Part 1).
6. `XADD` the identical payload a second time directly and confirm the
   timeline's member count doesn't change (Part 2).
7. `XADD` a payload missing `author_id`, then create a real post right
   after it, and watch the worker's log and the dead-letter stream
   (Part 3).
8. Create a post and query the `outbox` table immediately, then again a
   couple seconds later, to see `sent_at` go from null to set (Part 4).
9. Afterward: stop the local app and worker, remove `echo-demo-redis`,
   so no stage-04c demo leftovers affect any other stage's demo or the
   test suite.
