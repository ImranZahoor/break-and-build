# Stage 03: horizontal scaling

Stage 02 ended on a wall it could not move: a single app process pegged
at its CPU allocation, with the database sitting idle behind it. Vertical
scaling bought a bigger box and a bigger pool, pushed the wall back, and
then ran out of room, because one process on one machine can only grow so
far. Stage 03 takes the other road. Instead of one bigger Echo, it runs
several copies of the same Echo behind a load balancer, and splits the
work across them.

## What horizontal scaling did

The topology is in `docker-compose.horizontal.yml`: an nginx load
balancer (host port 8088) in front of two identical app replicas
(`app1`, `app2`), plus the shared backing services they both talk to.
Adding the second replica is the entire mechanism. Each instance is the
same image with the same environment, and nginx round-robins requests
across them, so two instances carry roughly twice the request volume one
could.

The measured result (full numbers in `stage-03-findings.md`, labeled
illustrative): two replicas at the same total CPU budget as stage-02's
tuned single box did roughly 2.3x the requests at a 0% error rate instead
of 6%, and the stage-01/02 `QueuePool` wall did not appear at all. Both
app instances sat pegged at their CPU ceiling while Postgres stayed near
idle, the same shape stage 02 found, except the fix is now additive: the
CPU-bound work is spread across more boxes, and you add throughput by
adding instances.

But adding the second instance is also what broke the app, immediately,
before any of that payoff. That break is the real lesson of the stage,
and it is documented in full in `stage-03-findings.md`. The short
version: the stage-01 app kept two pieces of state inside the app process
itself, a session dictionary in memory and uploaded files on local disk.
With one instance that is invisible and fine. With two instances behind a
load balancer it is a coin flip on every request, because the instance
that has a user's session or a user's uploaded file is often not the
instance nginx routes the next request to. Logged-in users got randomly
logged out; uploaded images 404'd about half the time.

The fix was not to tune the load balancer. It was to move that state out
of the process to somewhere every instance can reach: sessions to Redis,
media to a shared object store (MinIO here, any S3-compatible store in
production). Once the instances hold no request-specific state of their
own, they become genuinely interchangeable, which is the property the
load balancer assumed all along.

## Why sticky sessions are an anti-pattern

There is a tempting shortcut at the load balancer: sticky sessions (also
called session affinity). The load balancer hashes something stable about
the client, usually a cookie or source IP, and always sends that client
back to the same instance. With stickiness, the session dictionary and
the local-disk files suddenly work again, because a given client keeps
hitting the one instance that has its state.

It is tempting because it is a one-line change on the load balancer and
it touches none of the application code. It is an anti-pattern because it
does not fix the problem, it hides it, and it buys that concealment by
giving up most of what horizontal scaling was for:

- **It pins load, not just sessions.** Affinity is only as even as the
  clients are. One heavy client, or a burst of traffic hashing to the
  same instance, overloads that instance while its neighbor sits idle.
  The load balancer can no longer balance load, which was its job.
- **It turns every deploy and every crash into data loss.** The state
  still lives in one process's memory and on one container's disk. When
  that instance restarts (a deploy, a crash, an autoscaler scaling in),
  every session it held is gone and every file it was the only copy of is
  gone. Users pinned to it get logged out and their images disappear, the
  exact stage-03 break, just triggered by a restart instead of by round
  robin.
- **It fights autoscaling.** Adding a third instance does nothing for the
  clients already pinned to the first two. Removing an instance strands
  everyone pinned to it. The fleet can no longer be treated as a pool of
  equals, which is the assumption every autoscaler and rolling deploy is
  built on.
- **It does not help shared reads at all.** Even with perfect affinity,
  one user viewing another user's uploaded image still needs that image
  to be readable from whatever instance serves the page. Local-disk media
  cannot satisfy that no matter how the load balancer routes, because the
  file physically exists on only one instance.

What stickiness would have cost here, concretely: the app would appear to
work, so the real defect (state trapped in the process) would stay in the
code, undiagnosed, until the first deploy or the first crash logged
everyone out and lost their media. It trades a loud, reproducible,
first-request failure for a quiet one that shows up later, under worse
conditions, and looks like a different bug. The honest fix costs more up
front (a session backend and an object store) and pays that back by
making the instances truly stateless and the fleet truly elastic.

## The new shared dependencies and single points of failure

Making the instances stateless does not make state disappear. It moves it
to shared infrastructure, and that infrastructure is new, and it is
shared. Stage 03 introduced three new things that every instance now
depends on, each of which is a single point of failure in the compose
setup as written:

- **The load balancer (nginx).** Every request now enters through it. If
  it goes down, all of Echo is unreachable even though every app instance
  is healthy.
- **Redis (sessions).** Every authenticated request reads a token from
  Redis. If Redis goes down, nobody can be authenticated on any instance,
  which is worse than the stage-01 single-process store, because now one
  outage logs out the whole fleet at once.
- **The object store (media).** Every upload and every image view goes
  through it. If it goes down, media stops working everywhere at once.

This is a real tradeoff, not a regression to apologize for. Stage 01 had
one single point of failure, the one app process, which was also the
whole app. Stage 03 has more moving parts, but each one is a purpose-built
piece of infrastructure that is designed to be made redundant, which the
single app process was not.

Redundancy is how each of these stops being a single point of failure,
and the shape is the same for all three: run more than one, and put
something in front that routes around a dead one.

- **The load balancer** is made redundant by running two or more of them
  and failing between them below the HTTP layer, with DNS failover or a
  floating/virtual IP, so losing one nginx does not lose the entrance.
- **Redis** is made redundant with replication plus automatic failover
  (Redis Sentinel or Cluster, or a managed equivalent), so a replica is
  promoted when the primary dies and sessions survive the loss of any one
  node.
- **The object store** is made redundant the same way real object stores
  already are: multiple nodes with the data replicated across them (a
  multi-drive/multi-node MinIO deployment, or a managed service like S3
  that does this for you), so no single disk or node holds the only copy.

The compose file in this repo runs exactly one of each, because it is a
teaching setup on a laptop, not a production deployment. What this stage
earned is the right shape: the state now lives in systems whose job is to
be replicated, instead of being trapped in an app process whose job is
not. The load balancer work in Task 4 is the first small piece of this
same idea applied one level up: a passive health check
(`max_fails`/`fail_timeout` with `proxy_next_upstream` in
`ops/nginx.conf`) so a single dead app instance is taken out of rotation
and retried around, instead of taking a share of traffic down with it.

## The decision rules

- **Reach for horizontal scaling when vertical scaling has run out, or
  before you need the availability.** The stage-02 rule was that vertical
  scaling buys time, not a way out, because one box has a ceiling. When
  you are near that ceiling, or when you cannot tolerate the whole app
  dying with one box, you add instances. Horizontal scaling is also the
  only one of the two that improves availability, because one box can
  always fail.

- **Before you add the second instance, make the app stateless.** Any
  state kept in a process's memory or on its local disk is a break waiting
  for the first load balancer. Find it first (sessions, uploaded files,
  in-process caches, anything written to local disk) and move it to a
  shared store. The order matters: statelessness is the precondition for
  horizontal scaling, not a cleanup you do afterward.

- **Never reach for sticky sessions to make stateful instances work.**
  Stickiness is the signal that state is still trapped in the process.
  Treat the urge to enable it as a prompt to go find and externalize that
  state instead. The only legitimate uses of affinity are performance
  optimizations (warm local caches) on top of an app that is already
  correct without it, never as the thing that makes the app correct.

- **Every piece of shared state you introduce is a new dependency, so
  plan its redundancy up front.** The moment sessions live in Redis and
  media lives in an object store, those are load-bearing. Decide how each
  one survives losing a node (replication and failover) as part of
  introducing it, not after the first outage teaches you it was a single
  point of failure.

- **Know which shared dependency becomes the next wall.** Horizontal
  scaling spreads the app tier across many boxes, but they all lean on the
  same database. Stage 03 ends with the app instances CPU-bound and
  Postgres nearly idle, so there is room to add instances now, but each
  one opens its own connections and runs its own queries against that one
  database. The data tier is where the next stage has to look.
