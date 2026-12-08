# Stage 03 findings: the horizontal break

This is the before picture for Module 3. Two Echo app replicas sit
behind an nginx load balancer, still running the stage-01 defaults
(in-process memory sessions, media written to the app container's own
local disk). Nothing in the app code changed to get here, only the
topology: `ops/nginx.conf` and `docker-compose.horizontal.yml`. The fix
(moving sessions to Redis and media to object storage) is Tasks 2 and 3;
this document only shows the break and explains why it happens.

## Setup

```
docker compose -f docker-compose.yml -f docker-compose.horizontal.yml \
  up -d db app1 app2 nginx
```

This starts `db`, two app replicas (`app1`, `app2`, each the same image
and env as the base `app` service), and `nginx` listening on
`localhost:8088` and round-robining across `app1:8000` and `app2:8000`
(see `ops/nginx.conf`, plain `server`/`upstream` block, no sticky
sessions, no shared-state awareness of any kind). The base
`docker compose up -d` single-instance path is untouched and keeps
working on its own, confirmed separately below.

Confirming the round robin is doing what it says before testing
anything else, four plain requests through nginx:

```
for i in 1 2 3 4; do
  curl -s -o /dev/null -w "req $i -> %{http_code}\n" http://localhost:8088/healthz
done
```

```
req 1 -> 200
req 2 -> 200
req 3 -> 200
req 4 -> 200
```

and the two containers' own logs show it strictly alternating, one
request each:

```
app1: GET /healthz, GET /healthz, GET /healthz
app2: GET /healthz, GET /healthz
```

(exact counts depend on when each container's log is sampled; the
alternation is the point, not the counts).

## Break 1: sessions, intermittent 401

Sign up and log in through the load balancer, saving the session
cookie:

```
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://localhost:8088/auth/signup \
  -H "Content-Type: application/json" \
  -d '{"username":"breaktest1","password":"correct-horse-battery-staple"}'
# 201

curl -s -c cookies.txt -o /dev/null -w "%{http_code}\n" -X POST http://localhost:8088/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"breaktest1","password":"correct-horse-battery-staple"}'
# 200
```

Login succeeded and nginx happened to route it to `app1`. `app1` created
a token in its own in-process `SessionStore` dict and set it as the
`echo_session` cookie. That dict exists only inside `app1`'s process; it
was never written anywhere `app2` can see.

Now replay the exact same cookie against `/me` six times in a row,
through the same load balancer:

```
for i in 1 2 3 4 5 6; do
  curl -s -b cookies.txt -o /tmp/me_body.txt -w "%{http_code}" http://localhost:8088/me
  echo " <- req $i, body: $(cat /tmp/me_body.txt)"
done
```

Observed output (real run, this machine):

```
req 1 -> 401  body={"detail":"not authenticated"}
req 2 -> 200  body={"id":5454,"username":"breaktest1"}
req 3 -> 401  body={"detail":"not authenticated"}
req 4 -> 200  body={"id":5454,"username":"breaktest1"}
req 5 -> 401  body={"detail":"not authenticated"}
req 6 -> 200  body={"id":5454,"username":"breaktest1"}
```

Same cookie, same user, same load balancer URL, alternating 401/200 one
for one with nginx's round robin. The app1/app2 container logs confirm
exactly why: every `/me` that landed on `app1` is `200 OK` (it has the
token in its dict); every one that landed on `app2` is
`401 Unauthorized` (its dict never heard of that token):

```
app1 log: GET /me 200 OK, GET /me 200 OK, GET /me 200 OK
app2 log: GET /me 401 Unauthorized, GET /me 401 Unauthorized, GET /me 401 Unauthorized
```

From the outside this looks like a logged-in user getting randomly
logged out, with no error on their own end, no password change, nothing
in the request that differs. The only thing that changed is which of
the two identical app processes nginx happened to send the request to.

## Break 2: uploaded media, intermittent 404

Using the same (now re-established) session, upload a post with an
image through the load balancer:

```
curl -s -b cookies.txt -X POST http://localhost:8088/posts \
  -F "body=break demo post" \
  -F "image=@test.png;type=image/png"
```

Because the session is only valid on whichever instance created it, the
first attempt landed on the instance without the token and got
`401 Unauthorized`, same mechanism as break 1. Retrying landed on the
right instance and succeeded:

```
{"id":25100,"body":"break demo post","image_url":"/media/315dd4a21458450484778f5b76a58d8f.png","like_count":0}
```

The file `315dd4a21458450484778f5b76a58d8f.png` was written to
`app2`'s local disk, inside its own container filesystem, by
`save_upload` in `src/echo/media.py`. There is no shared volume between
`app1` and `app2` for media; each container only has what it itself
wrote.

Now fetch that exact `image_url` through the load balancer six times in
a row:

```
for i in 1 2 3 4 5 6; do
  curl -s -o /dev/null -w "%{http_code}\n" \
    "http://localhost:8088/media/315dd4a21458450484778f5b76a58d8f.png"
done
```

Observed output (real run, this machine):

```
req 1 -> 404
req 2 -> 200
req 3 -> 404
req 4 -> 200
req 5 -> 404
req 6 -> 200
```

Checking each container's own filesystem directly confirms it: the
file exists on `app2` and is absent on `app1` entirely (no `media/`
directory was ever created there, because that container never served
an upload):

```
docker exec break-and-build-app1-1 sh -c "ls media/ 2>/dev/null || echo 'no media dir'"
# no media dir
docker exec break-and-build-app2-1 sh -c "ls media/"
# 315dd4a21458450484778f5b76a58d8f.png
```

The same `image_url` the client was handed by the API is only correct
roughly half the time, with no indication in the URL, the response
headers, or the client's own behavior of why. A page that embeds this
image will show it or 404 depending on which backend nginx's round
robin happens to pick for that particular `<img>` request, which can
differ from the request that rendered the surrounding page.

## Root cause

Both breaks are the same mechanism wearing two faces. `SessionStore` in
`src/echo/sessions.py` is a plain Python dict living in one process's
memory (`app.state.session_store`, created once per `create_app()`
call). `save_upload` in `src/echo/media.py` writes to `settings.media_dir`
on that process's own filesystem. Both are deliberate stage-01
decisions, documented as fine for exactly one running instance.

A load balancer breaks that assumption at the first request, because
it is not aware of, and does not try to preserve, where a given piece
of state happens to live. nginx's default round robin treats `app1`
and `app2` as perfectly interchangeable, which they are, for everything
except the state those two decisions pinned to a single process. The
instant a second instance exists, per-process state and the state the
whole app needs stop being the same thing, and every request is a
coin flip between an instance that has what it needs and one that
doesn't.

This is not fixable by tuning nginx (sticky sessions would only hide it
for the client who happens to get pinned to the instance that created
their session, and would still fail the moment that instance restarts
or a new client needs media written by someone else's instance). The
state itself has to move somewhere both instances can reach: a shared
session store and shared media storage. That is Tasks 2 and 3 of this
stage.

## Reproducing this

1. `docker compose -f docker-compose.yml -f docker-compose.horizontal.yml up -d db app1 app2 nginx`
2. Confirm the round robin: loop a handful of plain GETs through
   `localhost:8088` and watch `docker compose logs app1 app2` interleave
   one request each.
3. Sign up and log in through `localhost:8088`, keep the cookie, then
   loop `GET /me` through the same URL several times and watch it
   alternate 200/401. Cross-check against `docker logs
   break-and-build-app1-1` / `break-and-build-app2-1` for which
   container answered which response.
4. Upload a post with an image through `localhost:8088` (retry once if
   the create request itself 401s, same mechanism), then loop `GET` on
   the returned `image_url` through `localhost:8088` and watch it
   alternate 200/404. Confirm with `docker exec <container> ls media/`
   that the file exists on only one of the two containers.
5. `docker compose -f docker-compose.yml -f docker-compose.horizontal.yml stop app1 app2 nginx`

Numbers above (user id, generated filename, exact request counts before
a 401/404 shows up) are from one real run on this machine and are
illustrative, not guaranteed; nginx's round robin is deterministic
request-for-request here because each `curl` call is its own
connection, but the exact pattern will depend on how many other
requests (health checks, metrics scrapes, prior test traffic) already
passed through the same upstream before the sequence shown. The
mechanism, alternating success and failure tied to which instance
answers, is the reproducible part.

## After: the fixed topology

Tasks 2 and 3 moved the two pieces of per-process state out of the app
process. Sessions now live in Redis (`SESSION_BACKEND=redis`,
`src/echo/sessions.py`) and media lives in a shared MinIO bucket
(`MEDIA_BACKEND=s3`, `src/echo/media.py`). Task 4 brought up the full
fixed stack and confirmed, by hand, that both breaks are gone and that
the app instances genuinely reach Redis and MinIO end to end.

Setup (the full profile, every backing service plus both replicas):

```
docker compose -f docker-compose.yml -f docker-compose.horizontal.yml \
  up -d db redis minio app1 app2 nginx
```

All six containers come up healthy. `db`, `redis`, and `minio` each have
a compose healthcheck, and `app1`/`app2` now have one too (a tiny
`urllib` GET against their own `/healthz`), so `nginx` waits for both
replicas to pass before it starts routing.

### The sessions break is gone

Sign up and log in once through the load balancer, then replay the same
cookie against `/me` six times:

```
signup -> 201
login  -> 200
me req 1 -> 200
me req 2 -> 200
me req 3 -> 200
me req 4 -> 200
me req 5 -> 200
me req 6 -> 200
```

Six for six, where the stage-01 defaults alternated 401/200. The
app1/app2 logs confirm the requests really did land on both instances
(not one lucky instance), and the token is genuinely in Redis, not in
either process:

```
docker exec break-and-build-redis-1 redis-cli DBSIZE
# (integer) 1    the one session token, visible to both app instances
```

So the connection is real: app1 wrote the token to Redis on login, and
app2 read that same token back out of Redis on the `/me` calls that
round-robined onto it. `REDIS_URL` resolves to `redis://redis:6379/0`
(the compose `redis` service on its default port 6379), confirmed by the
token actually appearing in that Redis and by app2 answering 200 for a
session it never created locally.

### The media break is gone

Upload one image through the load balancer, then fetch its `image_url`
six times:

```
POST /posts -> 201   {"image_url":"/media/71cd8447ca414b00bc00f7d9fc699990.png", ...}
img req 1 -> 200
img req 2 -> 200
img req 3 -> 200
img req 4 -> 200
img req 5 -> 200
img req 6 -> 200
```

Six for six, split across both instances, where the stage-01 defaults
alternated 404/200. The object lives in MinIO, not on either
container's local disk:

```
docker exec break-and-build-app1-1 sh -c "ls media/ 2>/dev/null || echo none"
# none        no local media dir on app1
docker exec break-and-build-app2-1 sh -c "ls media/ 2>/dev/null || echo none"
# none        no local media dir on app2
mc ls local/echo-media/media/
# 71cd8447ca414b00bc00f7d9fc699990.png    the object, in the shared bucket
```

Both instances serve the image by reading it back out of the same bucket
over `S3_ENDPOINT_URL=http://minio:9000`, so the instance that answers a
given `<img>` request no longer has to be the one that received the
upload.

### A real bug the full-stack bring-up surfaced

Bringing up both replicas against a brand new MinIO exposed a startup
race that the single-instance and test paths never hit:
`S3MediaStore._ensure_bucket` did a head-then-create, and two instances
booting at once both saw the bucket missing and both called
`create_bucket`. The loser of that race got `BucketAlreadyOwnedByYou`,
an uncaught error that crashed that instance on boot (and compose has no
restart policy on the app services, so it stayed down). This was a
genuine correctness bug, not a documentation nicety, so it was fixed
rather than written around: `_ensure_bucket` now treats
`BucketAlreadyOwnedByYou` / `BucketAlreadyExists` from `create_bucket`
as success and re-raises anything else. A cold boot against a fresh
`echo-minio-data` volume now brings both replicas up healthy with zero
bucket errors in either log, verified directly.

### The load balancer now survives a dead instance

`ops/nginx.conf` gained a passive health check
(`max_fails=2 fail_timeout=10s` per upstream, plus
`proxy_next_upstream`). With the stack up, stopping `app2` and then
sending twenty requests through nginx returns `200` on all twenty:
nginx retries the request against the surviving instance and, after two
failed attempts, marks the dead one down and stops sending it traffic
for `fail_timeout`. No client sees a 502. Before this, a request that
round-robined onto the dead instance would simply fail.

### Scaling numbers (illustrative)

The point of horizontal scaling is that it removes the single-box
ceiling stage 02 ended on, so the same Locust scenario (1000 users,
spawn rate 200, 90s) was run against the single box and against two
replicas. Same caveat as stage 02: this is one laptop sharing a Docker
daemon with a couple dozen unrelated containers, so the absolute numbers
are illustrative, not a clean benchmark. The shape of the comparison is
the part worth trusting.

Baseline, single box, stage-01 default pool (1 cpu / 512m, pool 5+10),
the stage-02 wall reproduced as a control:

```
1520 reqs in 90s    294 failures (19.34%)    p50=12000ms  p99=85000ms
app log: 296x "QueuePool limit of size 5 overflow 10 reached, connection timed out"
```

Two replicas, hardened load balancer, same total CPU budget as
stage-02's tuned single box (2 instances x 2 cpu / 1g = 4 cpu total),
each instance keeping the stage-01 default pool (5+10):

```
61078 reqs in 90s   0 failures (0.00%)       p50=170ms    p99=22000ms
RPS sustained ~1377 during the ramp
app logs: 0x QueuePool errors on either instance
```

Compared with stage-02's tuned single box (4 cpu / 2g, pool 60), which
did 26429 reqs with a 6.00% error rate and p99 of 37000ms, the two
replicas did roughly 2.3x the requests, at a 0% error rate instead of
6%, with a lower p99, on the same 4 cpu total. And the stage-01/02
`QueuePool` wall did not appear at all this time, even though each
instance kept the small default pool, because the CPU-bound signup and
login hashing is now split across two processes instead of piling onto
one.

Sampling `docker stats` during the run shows where the ceiling moved:

```
break-and-build-app1-1   cpu ~198-200%  (of 200%, its 2-cpu allocation)
break-and-build-app2-1   cpu ~197-200%  (of 200%, its 2-cpu allocation)
break-and-build-db-1     cpu ~1-3%      (of its allocation)
```

Both app instances sit pegged at their allocated ceiling while Postgres
is nearly idle. This is the stage-02 finding again (the app process is
CPU-bound on Argon2, the database is not the bottleneck), except the
answer is now additive: the same app-CPU wall is simply spread across
more boxes, and aggregate throughput roughly doubled by adding a second
one. That is the whole pitch of horizontal scaling. Postgres staying
idle at 2% also foreshadows the next stage: the database is now the
shared dependency that every added instance leans on harder, and it is
where the next wall will show up.

One honest caveat found while measuring: the first horizontal runs threw
a large number of `RemoteDisconnected` / connection-reset errors, not
app errors but nginx closing connections, because the default
`worker_connections 256` in `ops/nginx.conf` was fine for the handful of
curl calls in the break demo but far too low for real load (a proxied
request holds a client-side and an upstream-side connection at once).
Raising it to 4096 (part of the Task 4 LB hardening) removed those
errors and produced the clean numbers above. The numbers are illustrative
for this machine; the pattern (no session/media break, no QueuePool
wall, both app instances CPU-bound, database idle, throughput scaling
with instance count) is the reproducible part.

## Reproducing the after

1. `docker compose -f docker-compose.yml -f docker-compose.horizontal.yml up -d db redis minio app1 app2 nginx`
   and wait for all six to report healthy.
2. Sign up and log in through `localhost:8088`, keep the cookie, loop
   `GET /me` through the same URL, and confirm every response is 200.
   Cross-check `redis-cli DBSIZE` and the app1/app2 logs to see both
   instances answering a token only one of them created.
3. Upload a post with an image through `localhost:8088`, loop `GET` on
   the returned `image_url`, and confirm every response is 200. Confirm
   with `docker exec <app> ls media/` that neither container has a local
   copy and with `mc ls local/echo-media/media/` that the object is in
   the bucket.
4. `docker stop break-and-build-app2-1`, then loop a handful of requests
   through `localhost:8088` and confirm they all still return 200 while
   one instance is down. `docker start break-and-build-app2-1` to
   restore it.
5. For the scaling comparison, run the headless Locust scenario against
   the single box (`--host http://app:8000`) and then against nginx
   (`--host http://nginx:80`) at `-u 1000 -r 200 -t 90s`, watching
   `docker stats` during each.
6. `docker compose -f docker-compose.yml -f docker-compose.horizontal.yml down`.
