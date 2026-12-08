# Stage 04a findings: the stale read, and read-your-writes fixing it

This is the raw material for the Module 4a lesson: a real streaming
replica, a real stale read against it, and read-your-writes (Task 3)
shown closing the gap for the one case it closes. Numbers below (user
ids, post ids, exact millisecond gaps) are from one real run on this
machine and are illustrative; the mechanism is the reproducible part.

## Setup

```
docker compose up -d db db-replica app
```

Confirm the replica is actually streaming before trusting anything
measured against it:

```
docker exec break-and-build-db-1 psql -U echo -d echo -c \
  "select application_name, state, sync_state from pg_stat_replication;"
```

```
 application_name |   state   | sync_state
------------------+-----------+------------
 db-replica       | streaming | async
(1 row)
```

`async` is the default and the point: the primary does not wait for the
replica to apply a write before telling the client the write succeeded.

## A real bug the bring-up caught

The first attempt to demonstrate read-your-writes against the real
replica failed in a way that looked exactly like the bug it was supposed
to disprove: a brand-new user got `401` on `/me` immediately after
signup and login, and a just-created post `404`'d immediately after
being created, both for the author's own read. Comparing
`docker exec break-and-build-app-1 grep -c wrote_recently
/app/src/echo/sessions.py` (0 matches) against the working tree showed
the running `app` image predated the Task 3 commit that added
`wrote_recently`/`mark_recent_write`: a stale Docker image, not a code
defect. `docker compose build app && docker compose up -d app` picked up
the current code and the behavior below is from that rebuilt image.
Worth calling out on its own: this is the second stage in a row (see
stage-03's `BucketAlreadyOwnedByYou` race) where bringing up the real
stack, not just running the test suite, surfaced a problem the tests
could not have caught.

## Widening the lag window for the demo

On one laptop, over a loopback connection, a single-row write typically
replicates in well under a millisecond, too fast to reliably catch
with `curl`/`psql` round trips. Rather than fight that, the replica's
own `recovery_min_apply_delay` setting (a standard Postgres standby
parameter, reloadable without a restart) was set to artificially hold
WAL replay back by 3 seconds, purely for this demonstration:

```
docker exec break-and-build-db-replica-1 psql -U echo -d echo -c \
  "ALTER SYSTEM SET recovery_min_apply_delay = '3000';"
docker exec break-and-build-db-replica-1 psql -U echo -d echo -c \
  "SELECT pg_reload_conf();"
```

This is not a stage-04a feature or a production setting; it is a knob
turned on temporarily to make an always-true fact (replication is
asynchronous and therefore never instant) visible at human timescales,
then turned back off (`ALTER SYSTEM RESET recovery_min_apply_delay;`
+ reload) once the demo was captured.

## The stale read, at the psql layer

A plain write straight to the primary, then an immediate read from the
replica, with no app involved:

```
docker exec break-and-build-db-1 psql -U echo -d echo -c \
  "INSERT INTO lag_demo (note) VALUES ('stale-read-demo-2') RETURNING id, note, written_at;"
```

```
 id |       note        |          written_at
----+-------------------+-------------------------------
  2 | stale-read-demo-2 | 2026-12-08 19:21:00.834134+00
(1 row)
```

Reading the replica immediately, then again a second and two seconds
later, then again past the 3-second delay:

```
docker exec break-and-build-db-replica-1 psql -U echo -d echo -c \
  "SELECT id, note, written_at FROM lag_demo WHERE note = 'stale-read-demo-2';"
```

```
t=0s -> 0 rows
t=1s -> 0 rows
t=2s -> 0 rows
t=4s -> 1 row (id=2, stale-read-demo-2, written_at=2026-12-08 19:21:00.834134+00)
```

The row exists on the primary from the instant the `INSERT` commits.
The replica has no idea it exists for several seconds afterward, then
it appears all at once with the same `written_at` it was given on the
primary. The replica never has stale *content*, it is just behind in
*time*, which is the whole shape of asynchronous replication lag.

## The stale read, at the HTTP layer, and read-your-writes fixing it

Two users: `author_demo` follows nobody and posts; `follower_demo`
follows `author_demo` and only reads. Both signed up and logged in
normally. The follower's own `wrote_recently` marker (set by their
login, 5-second window) was allowed to expire before the test write, so
their feed read genuinely falls through to the replica and is not
accidentally rescued by their own read-your-writes:

```
# author creates a post: a write, always to the primary
curl -s -b author_cookies.txt -X POST http://localhost:8000/posts -F "body=fresh post for lag demo"
```

```
{"id":8,"body":"fresh post for lag demo","image_url":null,"like_count":0}
```

Immediately (`t=0s`), the follower, who did not just write anything and
so routes to the replica, reads the feed and the post directly by id:

```
curl -s -b follower_cookies.txt http://localhost:8000/feed
curl -s -b follower_cookies.txt http://localhost:8000/posts/8
```

```
GET /feed      -> 200  []
GET /posts/8   -> 404  {"detail":"post not found"}
```

The post the author just created a moment ago, committed on the primary,
is invisible to a different user's ordinary read. This is the stale
read the whole stage is about: not a bug in the app, a direct and
correct consequence of routing reads to an asynchronous replica.

In the same instant, the author reads their own fresh post:

```
curl -s -b author_cookies.txt http://localhost:8000/posts/8
```

```
{"id":8,"body":"fresh post for lag demo","image_url":null,"like_count":0}
```

`200`, correct, because `create_post` called
`session_store.mark_recent_write(user.id)` right after committing, and
`get_user_aware_read_session` (`src/echo/sessions.py`) saw that marker
and routed this read to the primary instead of the replica. The same
mechanism was checked for the signup/login path too: a brand-new user's
very first `GET /me`, run immediately after `signup`+`login` with no
post involved, also returned `200` rather than a false `401`.

Four seconds later (past the 3-second apply delay), the follower retries
with no change on their end, same cookie, same requests, and the
post has caught up:

```
curl -s -b follower_cookies.txt http://localhost:8000/feed
curl -s -b follower_cookies.txt http://localhost:8000/posts/8
```

```
GET /feed      -> 200  [{"id":8,"author_id":5,"body":"fresh post for lag demo","image_url":null}]
GET /posts/8   -> 200  {"id":8,"body":"fresh post for lag demo","image_url":null,"like_count":0}
```

Nothing changed about the request; the replica simply finished
catching up.

## What read-your-writes does not cover

`mark_recent_write` is only called from `auth.py` (signup, login) and
`posts.py` (`create_post`). Follow, unfollow, like, and unlike (all in
`social.py`) commit through the primary like any other write, but none
of them set the marker. A user who, say, follows someone and then
immediately reloads their feed expecting the new followee's posts to
appear has no read-your-writes protection for that specific action; if
reads are routed to a lagging replica, that feed reload can still miss
the fresh follow edge or a post from a user they just followed, for
exactly the reasons shown above. This is a known gap, not something this
stage closes; read-your-writes here covers the three writes it was built
for, not every write in the app.

## Reproducing this

1. `docker compose up -d db db-replica app` and confirm `pg_stat_replication`
   shows `db-replica` as `streaming`.
2. Rebuild `app` if its image predates the current `sessions.py`
   (`docker exec break-and-build-app-1 grep -c wrote_recently
   /app/src/echo/sessions.py` should be nonzero).
3. Widen the window for a human-visible demo: `ALTER SYSTEM SET
   recovery_min_apply_delay = '3000';` + `SELECT pg_reload_conf();` on
   `db-replica`.
4. `INSERT` a row directly on the primary via `psql`, then `SELECT` it
   back from the replica at `t=0s, 1s, 2s, 4s` and watch it go from
   absent to present.
5. Sign up and log in an author and a follower, have the follower follow
   the author, wait 6s (past the follower's own read-your-writes
   window), have the author post, then immediately compare the
   follower's `/feed` and `/posts/{id}` (stale, served by the replica)
   against the author's own `/posts/{id}` (fresh, served by the primary
   via read-your-writes). Retry the follower's requests a few seconds
   later and watch them catch up.
6. Revert the demo-only delay: `ALTER SYSTEM RESET
   recovery_min_apply_delay;` + `SELECT pg_reload_conf();` on
   `db-replica`.
