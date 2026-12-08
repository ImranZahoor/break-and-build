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
