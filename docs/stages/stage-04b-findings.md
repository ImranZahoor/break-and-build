# Stage 04b findings: cache hit/miss, the stampede, and negative caching

This is the raw material for the Module 4b lesson: a real cache-aside
read-through layer in front of `GET /posts/{id}`, run against a real
Postgres and a real Redis, with the database's own query log used to see
which reads actually reached it. Numbers below (milliseconds, row counts)
are from one real run on this machine and are illustrative; the shape and
the mechanism are the reproducible part.

## Setup

Postgres and its replica were already running (`docker compose up -d db
db-replica`). The app ran locally (not in the `app` compose service) so
its stdout/stderr and a plain `uv run uvicorn` process were easy to
start and stop between demo sections, against the dockerized Postgres on
`localhost:5442` and a disposable Redis container:

```
docker run -d --name echo-demo-redis -p 6399:6379 redis:7-alpine

DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo \
REDIS_URL=redis://localhost:6399/0 \
CACHE_ENABLED=true \
CACHE_TTL_SECONDS=8 \
CACHE_NEGATIVE_TTL_SECONDS=5 \
uv run uvicorn echo.main:app --port 8010 --app-dir src
```

`CACHE_TTL_SECONDS=8` and `CACHE_NEGATIVE_TTL_SECONDS=5` are shortened
from the defaults (60s / 5s) purely so expiry could be watched on a human
timescale within a short demo session; the mechanism is identical at any
TTL.

To see which reads actually reach Postgres, the primary's own query log
was turned on for the duration of the demo:

```
docker exec break-and-build-db-1 psql -U echo -d echo -c \
  "ALTER SYSTEM SET log_statement = 'all';"
docker exec break-and-build-db-1 psql -U echo -d echo -c "SELECT pg_reload_conf();"
```

and reset back to `none` afterward. This is a demo tool, not a stage
feature: it logs every statement regardless of cache state, which is
exactly what makes "did this request reach the database" directly
observable instead of inferred.

A user and a post were created through the running app (`POST
/auth/signup`, `POST /auth/login`, `POST /posts`), giving post id `10`.

## Part 1: cache miss, then cache hit

Three back-to-back `GET /posts/10` requests, all within the 8-second TTL:

```
curl -s -w "time_total=%{time_total}s\n" http://localhost:8010/posts/10
curl -s -w "time_total=%{time_total}s\n" http://localhost:8010/posts/10
curl -s -w "time_total=%{time_total}s\n" http://localhost:8010/posts/10
```

```
{"id":10,"body":"cache demo post","image_url":null,"like_count":0}
time_total=0.0154s

{"id":10,"body":"cache demo post","image_url":null,"like_count":0}
time_total=0.0018s

{"id":10,"body":"cache demo post","image_url":null,"like_count":0}
time_total=0.0015s
```

The first read took about 15ms; the next two took under 2ms each, roughly
an order of magnitude faster. The database log for that same window
confirms why: exactly one `BEGIN` / query / `ROLLBACK` for the whole
three-request burst:

```
LOG:  statement: BEGIN;
LOG:  execute __asyncpg_stmt_9__: SELECT posts.id, posts.author_id, posts.body, posts.image_path, posts.created_at
	FROM posts
	WHERE posts.id = $1::INTEGER
DETAIL:  parameters: $1 = '10'
LOG:  execute __asyncpg_stmt_a__: SELECT count(*) AS count_1
	FROM likes
	WHERE likes.post_id = $1::INTEGER
DETAIL:  parameters: $1 = '10'
LOG:  statement: ROLLBACK;
```

Requests two and three never produced a line in the database log at all.
The cache is not just faster here in some abstract sense; it removed
the read from the database entirely for as long as the key stayed warm.

### Invalidation keeps the cache from going stale

A like on the same post (`POST /posts/10/like`) calls `cache.invalidate`
on `post:10`. The next `GET /posts/10` after the like shows `like_count`
go from `0` to `1` immediately, not after the TTL expires, and that read
is itself a fresh miss (a new, fast ~5ms database round trip), confirmed
by Redis directly:

```
docker exec echo-demo-redis redis-cli GET "post:10"
# {"id": 10, "body": "cache demo post", "image_url": null, "like_count": 1}
```

A read-through cache without an invalidation story would have kept
serving `like_count: 0` from the warm entry for up to the rest of the
TTL, which is exactly the staleness a cache-aside layer has to have an
answer for (see `stage-04b-caching.md`'s decision rules).

## Part 2: the stampede, before and after single-flight

### At the cache layer (the mechanism, isolated)

The Task 2 test (`tests/test_cache_stampede.py`) already proves this with
`fakeredis`; a short extra script here puts a cache-aside implementation
*without* the single-flight lock side by side with the shipped
`RedisCache`, both facing the same burst: 20 concurrent `get_or_set`
calls for one cold key, where the loader stands in for a 50ms database
round trip:

```
naive cache-aside (no single-flight): 20 concurrent requests for the same expired key -> 20 loader call(s)
RedisCache (single-flight lock): 20 concurrent requests for the same expired key -> 1 loader call(s)
```

Without the lock, every one of the 20 concurrent misses ran the loader
independently, because each one checked the cache, saw nothing, and
decided for itself to go fetch the value, no different conceptually
from 20 independent requests each causing its own database query. With
the lock, the first caller to miss runs the loader once; the other 19
wait on that caller's in-process lock and then re-read the now-warm
cache instead of also calling the loader. 20 loader calls becoming 1 is
the stampede being closed at the exact point it would otherwise occur,
for an arbitrarily larger N: single-flight bounds the herd to 1 call per
key per app instance regardless of how many concurrent requests land on
it. The lock does not make the loader call faster; it would still be 1
call with 2,000 concurrent requests instead of 20, same as with 20.

### At the HTTP layer, against the real app and real Postgres

To see the same bound hold under real concurrency, not just fakeredis:
with `post:10` warm from Part 1 (`like_count: 1`), the demo waited past
the jittered TTL window until Redis confirmed the key had actually
expired (`TTL post:10` returning `-2`), then fired 20 concurrent `curl`
requests at the same instant:

```
for i in $(seq 1 20); do
  curl -s -o /dev/null -w "%{http_code} " http://localhost:8010/posts/10 &
done
wait
```

```
200 200 200 200 200 200 200 200 200 200 200 200 200 200 200 200 200 200 200 200
```

All 20 succeeded. The database log for that exact window:

```
LOG:  statement: BEGIN;
LOG:  execute __asyncpg_stmt_9__: SELECT posts.id, ... FROM posts WHERE posts.id = $1::INTEGER
DETAIL:  parameters: $1 = '10'
LOG:  execute __asyncpg_stmt_a__: SELECT count(*) AS count_1 FROM likes WHERE likes.post_id = $1::INTEGER
DETAIL:  parameters: $1 = '10'
LOG:  statement: ROLLBACK;
```

One `BEGIN`, one post lookup, one like-count query, one `ROLLBACK` -- for
the entire 20-request burst landing on a just-expired hot key. This app
never had a "naive" code path to compare against (`RedisCache` always
has the lock; there was never a toggle to turn it off in production
code), so the before/after contrast that matters -- what a stampede looks
like with and without single-flight -- lives in the cache-layer run
above, where both implementations could be run side by side. This
HTTP-layer run is the same mechanism confirmed end to end, through the
real app and the real database, rather than inferred.

## Part 3: negative caching

Five `GET` requests for a post id that does not exist (`999999`),
`CACHE_NEGATIVE_TTL_SECONDS=5`:

```
http=404 time_total=0.0071s
http=404 time_total=0.0019s
http=404 time_total=0.0020s
http=404 time_total=0.0019s
http=404 time_total=0.0019s
```

Every request got a 404, correctly; the first took about 7ms (a real
database lookup that found nothing), the next four took about 2ms each.
The database log for that window shows exactly one query for id
`999999`:

```
LOG:  execute __asyncpg_stmt_9__: SELECT posts.id, ... FROM posts WHERE posts.id = $1::INTEGER
DETAIL:  parameters: $1 = '999999'
```

one occurrence, not five. Redis holds the negative marker directly:

```
docker exec echo-demo-redis redis-cli GET "post:888888"
# "__echo_cache_not_found__"
docker exec echo-demo-redis redis-cli TTL "post:888888"
# 5
```

(`888888` used here instead of `999999` only to get a clean TTL reading
immediately after the write; the mechanism is the same key either way.)
Without negative caching, a key that will never resolve -- someone
probing ids, a deleted post whose link is still shared around -- would
hit the database on every single request, forever. With it, the burst of
repeat requests for the same missing key costs one database query and
then nothing until the short negative TTL expires, at which point one
more request re-checks (in case the id has since become real) and the
cycle repeats.

## Reading these together

| | miss | hit | negative hit |
|---|---|---|---|
| first `GET /posts/10` | ~15ms, 1 db query | -- | -- |
| subsequent `GET /posts/10` | -- | ~1.5-2ms, 0 db queries | -- |
| first `GET /posts/999999` | ~7ms, 1 db query | -- | -- |
| subsequent `GET /posts/999999` | -- | -- | ~2ms, 0 db queries |
| 20 concurrent `GET /posts/10` on a just-expired key | -- | -- | 1 db query total (single-flight) |

All exact numbers above are from one run on one laptop and will vary run
to run; the pattern that does not vary is the one that matters for this
stage: a warm key removes the database read entirely, a hot key expiring
under concurrent load is bounded to one database hit instead of one per
concurrent request, and a key that can never resolve costs one database
hit per negative-TTL window instead of one per request.

## Reproducing this

1. `docker compose up -d db db-replica`, confirm both are healthy.
2. `docker run -d --name echo-demo-redis -p 6399:6379 redis:7-alpine`.
3. Turn on Postgres query logging for the demo window: `ALTER SYSTEM SET
   log_statement = 'all';` then `SELECT pg_reload_conf();` against the
   `db` container.
4. Run the app locally with `CACHE_ENABLED=true`,
   `DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo`,
   `REDIS_URL=redis://localhost:6399/0`, and short
   `CACHE_TTL_SECONDS` / `CACHE_NEGATIVE_TTL_SECONDS` for a fast demo.
5. Sign up, log in, create a post, then read it twice in a row and
   compare `curl -w` timings and the database log (Part 1); like it and
   read again to see invalidation (Part 1); wait for the TTL to expire
   and fire a burst of concurrent reads (Part 2); and read a nonexistent
   post id several times in a row (Part 3).
6. For the cache-layer-only stampede contrast (no live app needed): run a
   short script that builds a lock-free cache-aside implementation next
   to the shipped `RedisCache`, both against `fakeredis.FakeAsyncRedis()`,
   and fire 20 concurrent `get_or_set` calls at each for the same cold
   key.
7. Afterward: `ALTER SYSTEM RESET log_statement;` + reload, stop the
   local app, and remove `echo-demo-redis`, so no stage-04b demo
   leftovers affect any other stage's demo or the test suite.
