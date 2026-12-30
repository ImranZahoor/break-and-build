# Stage 04e findings: routing, the feed break, a hot shard, and resharding

This is the raw material for the Module 4e lesson: posts landing on
exactly the shard `shard_index_for(author_id)` predicts against three
real, disposable Postgres containers; the stage-01 feed join actually
failing to see cross-shard data once follows and posts are split across
separate databases, and the scatter-gather feed fixing it; one shard's row
count dwarfing the other two under a skewed (celebrity-shaped) posting
pattern even though the keys themselves land fairly; and the fraction of
keys that move under consistent hashing versus modulo when a fourth shard
is added. Exact ids, row counts, and fractions below are from one real run
on this machine and are illustrative; the mechanism -- a key always
routing to the same shard, a join that cannot cross a database boundary,
a single hot key dominating one shard's row count, and consistent hashing
bounding resharding cost to roughly `1/(N+1)` of keys versus modulo
reshuffling nearly everything -- is the reproducible part.

## Setup

Three shard containers were brought up alongside the existing primary
(`db`, host port 5442, already running from earlier stages):

```
docker compose up -d db db-shard-0 db-shard-1 db-shard-2
```

`db-shard-0`/`db-shard-1`/`db-shard-2` are plain, non-replicated
`postgres:16-alpine` instances on host ports 5445/5446/5447 (see
`docker-compose.yml`) -- unlike `db`/`db-replica`, shards do not stream
from each other at all; each is simply one of the N independent databases
`ShardRouter` routes a key to.

Each shard needs the same tables the primary has (`users`, `posts`,
`follows`, `likes`, `drops`, `drop_claims`, `outbox`) before anything can
be written to it, since every shard is a fully independent database, not
a schema sharing anything with the primary. The existing Alembic
migrations already describe that schema, so they were simply pointed at
each shard DSN in turn by overriding `DATABASE_URL` for the duration of
one `alembic upgrade head` call each (no new migration content, and no
`scripts/shard_migrate.py` needed -- three `alembic upgrade head` calls
is already reproducible):

```
for port in 5445 5446 5447; do
  DATABASE_URL="postgresql+asyncpg://echo:echo@localhost:${port}/echo" \
    uv run alembic upgrade head
done
# each prints:
#   Running upgrade  -> 0001, initial
#   Running upgrade 0001 -> 0002, add outbox table
```

The app ran locally with `SHARD_DATABASE_URLS` set to the three shard
DSNs and `DATABASE_URL` still pointing at the normal primary (5442):

```
DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo \
SHARD_DATABASE_URLS='["postgresql+asyncpg://echo:echo@localhost:5445/echo","postgresql+asyncpg://echo:echo@localhost:5446/echo","postgresql+asyncpg://echo:echo@localhost:5447/echo"]' \
uv run uvicorn echo.main:app --port 8010 --app-dir src
```

**The honest wrinkle, driving this through the real app rather than the
test fixtures:** signup (`POST /auth/signup`) and login always write to
and read from the primary -- `auth.py`'s routes use the plain
`Depends(get_session)`, never the shard router -- because only
`POST /posts`, `GET /posts/{id}`, and `GET /feed` were routed by
`ShardRouter` in this stage (Tasks 2-3). So a user created through the
real signup endpoint exists only in the primary's `users` table, not in
any shard's. `POST /posts` then opens a session on the author's own
shard and writes a `Post` row whose `author_id` is a foreign key to that
shard's *own, local* `users` table -- which has no row for an id that was
only ever inserted into the primary. Posting as a freshly signed-up user
hits that foreign-key constraint on the shard. For this demo, each demo
user therefore got one placeholder `User` row inserted directly on its
own shard (same id, a throwaway username/password hash) right after
signup, mirroring exactly what `tests/test_sharding_routing.py`'s and
`tests/test_sharding_feed.py`'s fixtures already do for the same reason:

```
docker exec break-and-build-db-shard-0-1 psql -U echo -d echo -c \
  "insert into users (id, username, password_hash) values (170, 'alice_170_shard_placeholder', 'x');"
```

This is not a workaround for a bug; it's the direct, honest consequence
of this stage only sharding the `Post`/`Follow` write and read paths, not
`User` signup -- named again in "Reading these together" and "Known
limits" below, and in the lesson doc.

## Part 1: routing -- each post lands on exactly the predicted shard

Four users were signed up against the running app (ids assigned
sequentially by the primary's `users` table, which already had rows from
earlier stages' demos, hence starting at 170 rather than 1):

```
uv run python -c "
from echo.sharding import ShardRouter
dsns = [
    'postgresql+asyncpg://echo:echo@localhost:5445/echo',
    'postgresql+asyncpg://echo:echo@localhost:5446/echo',
    'postgresql+asyncpg://echo:echo@localhost:5447/echo',
]
router = ShardRouter(dsns, unsharded_factory=object())
for uid in range(170, 174):
    print(uid, router.shard_index_for(uid))
"
# 170 0
# 171 1
# 172 0
# 173 2
```

Each user signed up, logged in, got a placeholder `User` row seeded on
its predicted shard (see Setup), and then posted through the real
`POST /posts` endpoint:

```
curl -s -X POST http://localhost:8010/auth/signup -H "Content-Type: application/json" \
  -d '{"username": "alice_170", "password": "demo-password-123"}'
# {"id":170,"username":"alice_170"}
curl -s -X POST http://localhost:8010/posts -F "body=hello from alice_170 on shard 0" ...
# {"id":1,"body":"hello from alice_170 on shard 0","image_url":null,"like_count":0}
```

(repeated for `bob_171` -> predicted shard 1, `carol_172` -> predicted
shard 0, `dave_173` -> predicted shard 2). Querying every shard's `posts`
table afterward confirms each post landed on exactly the shard its
author's id hashes to, and nowhere else:

```
docker exec break-and-build-db-shard-0-1 psql -U echo -d echo -c \
  "select id, author_id, body from posts order by id;"
#  id | author_id |              body
# ----+-----------+---------------------------------
#   1 |       170 | hello from alice_170 on shard 0
#   2 |       172 | hello from carol_172 on shard 0

docker exec break-and-build-db-shard-1-1 psql -U echo -d echo -c \
  "select id, author_id, body from posts order by id;"
#  id | author_id |             body
# ----+-----------+-------------------------------
#   1 |       171 | hello from bob_171 on shard 1

docker exec break-and-build-db-shard-2-1 psql -U echo -d echo -c \
  "select id, author_id, body from posts order by id;"
#  id | author_id |              body
# ----+-----------+--------------------------------
#   1 |       173 | hello from dave_173 on shard 2
```

Alice's and carol's posts (ids 170, 172, both hashing to shard 0) are on
shard 0 and nowhere else; bob's (171, shard 1) is only on shard 1;
dave's (173, shard 2) is only on shard 2. `shard_index_for(author_id)`
predicted every one of these before the request was even made.

A side effect worth naming here rather than only in "Known limits":
`GET /posts/{post_id}` scatters across every shard and returns the first
hit, because a bare post id carries no shard information. Since every
shard runs its own independent id sequence starting at 1, `id=1` exists
on all three shards at once (alice's on shard 0, bob's on shard 1,
dave's on shard 2). `GET /posts/1` is therefore genuinely ambiguous, and
resolves to whichever shard the scatter loop reaches first:

```
curl -s http://localhost:8010/posts/1
# {"id":1,"body":"hello from alice_170 on shard 0","image_url":null,"like_count":0}
```

This returns alice's post, not bob's or dave's, even though all three
have `id=1`. See "Known limits" below.

## Part 2: the feed join breaking, and the scatter-gather fix

A fifth user, `eve_174` (id 174, predicted shard 2), signed up, logged
in, and followed alice (170), bob (171), and dave (173) through the real
`POST /users/{id}/follow` endpoint:

```
curl -s -X POST http://localhost:8010/users/170/follow -c eve.jar -b eve.jar
# 204
curl -s -X POST http://localhost:8010/users/171/follow -c eve.jar -b eve.jar
# 204
curl -s -X POST http://localhost:8010/users/173/follow -c eve.jar -b eve.jar
# 204
```

All three returned 204. Then, in sharded mode, `GET /feed` for eve:

```
curl -s http://localhost:8010/feed -c eve.jar -b eve.jar
# []
```

Empty. This is the actual join breaking, not a bug introduced for the
demo: `follow_user` (`social.py`) still writes through the plain,
unsharded `get_session` -- only post writes/reads and the feed read were
routed by `ShardRouter` in this stage -- so eve's `Follow` rows landed on
the *primary*:

```
docker exec break-and-build-db-1 psql -U echo -d echo -c \
  "select follower_id, followee_id from follows where follower_id=174;"
#  follower_id | followee_id
# -------------+-------------
#          174 |         170
#          174 |         171
#          174 |         173
```

But `_scatter_gather_feed` reads the follower's followee ids from
`router.sessionmaker_for(follower_id)` -- eve's own *shard* (shard 2),
which has no `Follow` rows at all, because this stage never routed the
follow write. A single-database join (the stage-01 query) literally
cannot answer this feed either, for the same underlying reason stated
positively: `Post` rows for alice/bob/dave live on three separate
databases now, so no one `SELECT ... JOIN` can see all of them at once
regardless of where the `Follow` rows are.

Seeding eve's `Follow` rows directly onto her own shard instead -- the
same technique `tests/test_sharding_feed.py`'s `_seed_follower` helper
uses, and the honest stand-in for "also route the follow write by
shard," which this stage's scope stopped short of -- makes the
underlying mechanism (not the unsharded follow write) demonstrable:

```
docker exec break-and-build-db-shard-2-1 psql -U echo -d echo -c "
insert into users (id, username, password_hash) values (174, 'eve_174_shard_placeholder', 'x') on conflict (id) do nothing;
insert into users (id, username, password_hash) values (170, 'alice_170_shard_placeholder', 'x') on conflict (id) do nothing;
insert into users (id, username, password_hash) values (171, 'bob_171_shard_placeholder', 'x') on conflict (id) do nothing;
insert into follows (follower_id, followee_id) values (174, 170), (174, 171), (174, 173) on conflict do nothing;
"
```

Then the identical `GET /feed` call, same session, same running app:

```
curl -s http://localhost:8010/feed -c eve.jar -b eve.jar
# [{"id":1,"author_id":173,"body":"hello from dave_173 on shard 2","image_url":null},
#  {"id":1,"author_id":171,"body":"hello from bob_171 on shard 1","image_url":null},
#  {"id":1,"author_id":170,"body":"hello from alice_170 on shard 0","image_url":null}]
```

Three posts, from three different shards, merged and ordered newest
first (dave posted last, then bob, then alice, matching real wall-clock
order) -- exactly `_scatter_gather_feed`'s contract: read the follower's
own shard for followee ids, ask every shard for its matching posts, sort
the union by `(created_at, id)` descending, and truncate to `limit` in
Python, since no single database can run this join across three separate
Postgres instances.

The same mechanism, pinned precisely (ordering, limit truncation, the
`id DESC` tiebreak, and the same result as an equivalent single-database
join over identical rows) by the unit tests rather than one live run's
timestamps:

```
uv run pytest tests/test_sharding_feed.py -v
# tests/test_sharding_feed.py::test_scatter_gather_feed_returns_followees_posts_across_shards PASSED
# tests/test_sharding_feed.py::test_scatter_gather_matches_single_db_join PASSED
# tests/test_sharding_feed.py::test_scatter_gather_orders_ties_by_id_desc_across_shards PASSED
# 3 passed in 1.92s
```

Scatter-gather is the fallback this stage builds for a feed read that
has to cross shards; it is not the production answer. Stage 4c's
fan-out-on-write (`FANOUT_ENABLED`, `queue.py`/`timeline.py`/`worker.py`)
already avoids the scatter entirely by paying the fan-out once per post
at write time into a precomputed per-follower timeline, so a feed read
never has to ask every shard at all -- see the lesson doc for why that is
named as the real answer rather than scatter-gather.

## Part 3: a hot shard under skewed posting

`carol_172` (id 172, shard 0) posted 40 more times through the same
`POST /posts` endpoint, simulating one power user/celebrity posting far
more than everyone else -- the same shape as the stage-04b hot-key
problem, now at the shard level instead of the cache level:

```
for i in $(seq 1 40); do
  curl -s -o /dev/null -X POST http://localhost:8010/posts -F "body=power user post $i" -c carol.jar -b carol.jar
done
```

Row counts per shard afterward:

```
docker exec break-and-build-db-shard-0-1 psql -U echo -d echo -c "select count(*) from posts;"
#  42
docker exec break-and-build-db-shard-1-1 psql -U echo -d echo -c "select count(*) from posts;"
#  1
docker exec break-and-build-db-shard-2-1 psql -U echo -d echo -c "select count(*) from posts;"
#  1
```

Shard 0 carries 42 of 44 total rows. But the number of distinct *authors*
per shard stayed close to even -- 2 on shard 0 (alice and carol), 1 each
on shard 1 and shard 2:

```
docker exec break-and-build-db-shard-0-1 psql -U echo -d echo -c \
  "select author_id, count(*) from posts group by author_id order by author_id;"
#  author_id | count
# -----------+-------
#        170 |     1
#        172 |    41
```

The keys (user ids) landed fairly; the load didn't, because consistent
hashing routes a whole key to one shard and never splits one user's rows
across shards -- a single busy key is wholly whoever's shard it hashed
to. At this small a sample (4 users, 3 shards) that's illustrative, not
statistically convincing on its own, so `tests/test_sharding_skew.py`
makes the same point at a scale designed to be unambiguous (3 "power
users" with 5000 rows each against 1000 ordinary one-row users):

```
uv run pytest tests/test_sharding_skew.py -v
# tests/test_sharding_skew.py::test_skewed_keys_create_a_hot_shard PASSED
# tests/test_sharding_skew.py::test_adding_a_shard_moves_bounded_keys_consistent_vs_modulo PASSED
# 2 passed in 0.13s
```

`test_skewed_keys_create_a_hot_shard` asserts exactly this shape: every
shard gets a plausible, fair share of distinct keys (within a factor of
1.8x of even), while the busiest shard's row count still exceeds 1.5x
the even share, because at least one power user's 5000 rows land wholly
on a single shard regardless of how fairly the keys themselves were
distributed.

## Part 4: resharding -- consistent hashing versus modulo

Growing the live three-shard cluster to a fourth shard, using the same
`keys_moved_fraction`/`modulo_moved_fraction` helpers the router itself
is tested with, over 10,000 sample keys:

```
uv run python -c "
from echo.sharding import keys_moved_fraction, modulo_moved_fraction
sample_keys = range(10_000)
print(f'consistent hashing: {keys_moved_fraction(3, 4, sample_keys):.4f} of keys move (3 -> 4 shards)')
print(f'modulo (key % n):   {modulo_moved_fraction(3, 4, sample_keys):.4f} of keys move (3 -> 4 shards)')
"
# consistent hashing: 0.2279 of keys move (3 -> 4 shards)
# modulo (key % n):   0.7498 of keys move (3 -> 4 shards)
```

Consistent hashing moved about 23% of keys -- close to the theoretical
`1/(N+1) = 1/4 = 25%` a fourth shard should take on -- while naive
`key % n` modulo routing reshuffled about 75% of keys, because changing
the modulus changes nearly every key's remainder. The same property,
pinned as a passing assertion rather than one run's exact float:

```
uv run pytest tests/test_sharding_skew.py::test_adding_a_shard_moves_bounded_keys_consistent_vs_modulo -v
# tests/test_sharding_skew.py::test_adding_a_shard_moves_bounded_keys_consistent_vs_modulo PASSED
# 1 passed in 0.02s
```

(asserting `consistent_fraction < 0.35` and `modulo_fraction > 0.7`,
which the numbers above satisfy with room to spare).

## Reading these together

| | what happened | evidence |
|---|---|---|
| routing | each of 4 users' posts landed on exactly the shard `shard_index_for` predicted, and nowhere else | per-shard `psql` `select ... from posts`, matched against the predicted indices |
| post-id ambiguity | `GET /posts/1` scatters and returns the first hit; three different posts share `id=1` across the three shards | `GET /posts/1` returning alice's post, not bob's or dave's |
| feed break via the real follow route | a real `POST /users/{id}/follow` writes to the primary, not the follower's shard (follows weren't routed this stage); the sharded feed read looks on the follower's shard and finds nothing | `GET /feed` returning `[]` right after three successful 204 follows |
| feed fix via scatter-gather | seeding the same `Follow` rows directly on the follower's shard (mirroring the test fixtures) makes the scatter-gather read return the correct merged, time-ordered result | `GET /feed` returning dave's, bob's, and alice's posts in the right order, and `test_sharding_feed.py` passing |
| hot shard | one power user's 40 extra posts made shard 0 carry 42 of 44 total rows while author counts per shard stayed near-even | `psql` row counts per shard (42/1/1) and author counts (2/1/1); `test_skewed_keys_create_a_hot_shard` at a statistically convincing scale |
| resharding | growing 3 shards to 4 moved ~23% of keys under consistent hashing versus ~75% under modulo | `keys_moved_fraction`/`modulo_moved_fraction` output; `test_adding_a_shard_moves_bounded_keys_consistent_vs_modulo` passing |

All exact numbers above (user ids, row counts, moved-key fractions) are
from one run on one laptop and will vary run to run (especially the
live-demo row counts and ids, which depend on what earlier stages'
demos already left in the primary's `users` table); the pattern that
does not vary is the one that matters for this stage: a key always
routes to the same shard regardless of which request asks, a join
cannot cross a database boundary no matter which side of the join is
missing data, a single hot key's rows land wholly on one shard even
though keys overall distribute fairly, and consistent hashing bounds a
resharding event's cost to roughly the new shard's fair share of keys
while modulo routing does not bound it at all.

## Reproducing this

1. `docker compose up -d db db-shard-0 db-shard-1 db-shard-2`, confirm
   all four are healthy (`docker compose ps`).
2. Apply the schema to each shard (the primary's own tables already exist
   from earlier stage work):
   ```
   for port in 5445 5446 5447; do
     DATABASE_URL="postgresql+asyncpg://echo:echo@localhost:${port}/echo" \
       uv run alembic upgrade head
   done
   ```
3. Run the app locally with `SHARD_DATABASE_URLS` set to the three shard
   DSNs and `DATABASE_URL` left on the primary (5442):
   ```
   DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo \
   SHARD_DATABASE_URLS='["postgresql+asyncpg://echo:echo@localhost:5445/echo","postgresql+asyncpg://echo:echo@localhost:5446/echo","postgresql+asyncpg://echo:echo@localhost:5447/echo"]' \
   uv run uvicorn echo.main:app --port 8010 --app-dir src
   ```
4. Sign up and log in a user through the real `/auth/signup`/`/auth/login`
   endpoints, note its id, compute `shard_index_for(id)` with the
   `ShardRouter` constructor shown in Part 1, then insert one placeholder
   `User` row with that same id directly on the predicted shard (see
   Setup's "honest wrinkle") before posting as that user -- repeat for
   several users to reproduce Part 1's routing table.
5. Query each shard's `posts` table with `psql` to confirm the routing
   (Part 1).
6. Follow a few of those users through the real `/users/{id}/follow`
   endpoint, call `GET /feed`, and see it return `[]` even though the
   follows succeeded (Part 2's break). Then seed the same `Follow` rows
   (and placeholder followee `User` rows) directly on the follower's own
   shard and call `GET /feed` again to see the scatter-gather merge
   work. `uv run pytest tests/test_sharding_feed.py -v` reproduces the
   same mechanism without the manual seeding.
7. Post repeatedly as one user to reproduce the hot-shard row-count skew
   (Part 3), and/or run `uv run pytest tests/test_sharding_skew.py -v`
   for the statistically-sized version of the same point plus the
   resharding-movement assertion (Part 3/4).
8. Run the resharding snippet in Part 4 (or
   `uv run pytest tests/test_sharding_skew.py -v`) to see the
   consistent-hashing-versus-modulo movement fractions.
9. Afterward: stop the local app, then stop and remove the shard
   containers and their volumes so no stage-04e demo leftovers (the
   placeholder users, the skewed post counts) affect any other stage's
   demo or the test suite:
   ```
   docker compose stop db-shard-0 db-shard-1 db-shard-2
   docker compose rm -f db-shard-0 db-shard-1 db-shard-2
   docker volume rm break-and-build_echo-db-shard-0-data \
     break-and-build_echo-db-shard-1-data break-and-build_echo-db-shard-2-data
   ```
