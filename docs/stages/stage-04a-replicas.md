# Stage 04a: read replicas

Stage 03 ended with every app instance leaning on one database, CPU-bound
app tiers sitting next to a near-idle Postgres. Stage 04a takes the first
step into the data tier: a streaming read replica of the primary, reads
routed to it, writes always routed to the primary, and the lag that
splitting reads and writes buys you whether you asked for it or not.

## What a read replica buys

`docker-compose.yml` adds `db-replica`, a second Postgres that bootstraps
itself from the primary with `pg_basebackup` and then follows the
primary's WAL stream continuously (`ops/postgres/replica-entrypoint.sh`).
Postgres standbys reject writes by construction, so this is read-only for
free; nothing in the app has to enforce that.

Two things come out of this for a modest amount of new infrastructure:

- **It spreads read load off the primary.** The feed, a single post, and
  `/me` are now served by a second database that does its own query
  planning and its own disk/cache work, instead of competing with every
  write for the primary's connections and buffer cache.
- **It adds redundancy for reads.** A streaming replica is a second,
  independently-running copy of the data. It is not a substitute for
  backups and it does not make the primary itself redundant for writes,
  but a read-heavy workload gets some slack if the primary is briefly
  overloaded, and the replica is a natural promotion target if the
  primary is lost (not wired up in this stage; that is its own piece of
  work, not a side effect of adding the replica).

This local setup keeps WAL around for the replica with `wal_keep_size`
(see `docker-compose.yml`), a fixed amount of WAL kept on the primary
regardless of whether a replica is connected. A production replica
should use a replication slot instead: a slot makes the primary retain
exactly the WAL a specific replica still needs, however long that takes,
so a replica outage longer than `wal_keep_size` can cover does not force
a fresh `pg_basebackup`.

Wiring this into the app is one setting: `REPLICA_DATABASE_URL`
(`.env.example`, `src/echo/config.py`). Unset, `build_read_engine`
(`src/echo/db.py`) returns the primary engine itself, so single-database
behavior is unchanged, and every pre-replica test keeps passing with no
replica involved at all. Set, read-only routes bind to a distinct engine
against the replica while every write route keeps using `get_session`,
which never looks at `replica_database_url`. Writes always land on the
primary; reads land on the replica only when one is configured.

## The lag tradeoff

Streaming replication is asynchronous here (`sync_state: async` in
`pg_stat_replication`): the primary commits a write and tells the client
it succeeded without waiting for the replica to apply it. That is what
makes the replica cheap to add (the primary is never slowed down by
a replica that is busy or far away), and it is also what makes the
replica's data a few milliseconds (usually) to a few seconds (under
load, or over a slow link) behind the primary at any given instant.

The practical consequence, demonstrated against the real replica in
`stage-04a-findings.md`: a write that just committed on the primary can
be genuinely invisible to a read served by the replica, for however long
that specific row takes to replicate. This is not a bug in Postgres or
in the app's routing. It is the defined behavior of asynchronous
replication, and any app that routes reads to a replica inherits it the
moment it does so. The only way to make a replica read never stale is
synchronous replication, which gives that up by making every write wait
for the replica to catch up, trading away the exact latency win replicas
exist for.

## Read-your-writes

Most stale reads are tolerable: another user's feed being a few hundred
milliseconds behind is not something anyone notices. The one case that
reads as broken, not just slightly behind, is a user failing to see
their *own* action immediately after taking it: posting and not seeing
the post, logging in and getting kicked back out because the read that
checks the session landed on a replica that has not seen their account
yet.

The fix (`src/echo/sessions.py`) is a short-lived marker, not a routing
rule that applies to a whole user session forever: `mark_recent_write`
records that a given user id wrote something, `wrote_recently` checks
whether that happened within `RECENT_WRITE_WINDOW_SECONDS` (5 seconds).
`get_user_aware_read_session` checks this marker and, if it is set,
serves that request from the primary instead of the replica; otherwise
it falls through to the normal read engine. `current_user_read` uses the
same session so the auth lookup behind `/me` and the feed gets the same
treatment, not just the data query.

The marker is set in these places: signup, login (`routers/auth.py`),
`create_post` (`routers/posts.py`), and follow, unfollow, like, and
unlike (`routers/social.py`). That is a deliberate, narrow scope, not
full coverage of every write in the app. Drops are the one write left
out: `create_drop` sets no marker, and `GET /drops/{id}` reads through
the plain read session, not `get_user_aware_read_session`. A user who
claims or checks a drop right after it is created has no
read-your-writes protection for that read; if the row has not reached
the replica yet, it can still come back missing. This gap is
documented, not fixed, in this stage; closing it means deciding, action
by action, which writes are worth the primary-routing cost for the read
that follows them.

Read-your-writes also only protects the user who did the writing. A
different user reading the same data, someone who follows the author
and reloads their own feed, gets no special treatment and is routed
by the ordinary rule (replica if configured, primary otherwise),
lag and all. That is the entire reason the fix is scoped to the
author's own writes rather than to writes in general: making every
read primary-only again would erase the whole benefit of having a
replica.

## The decision rules

- **Route reads to a replica when the workload is read-heavy.** Echo's
  feed, post lookups, and `/me` vastly outnumber its writes; splitting
  those reads onto a replica frees the primary's connections and cache
  for the writes that have to land there. A write-heavy workload gets
  little from this and should not bother.

- **Writes always go to the primary, with no exceptions and no
  per-request decision.** `build_engine` never looks at
  `replica_database_url` at all, so there is no code path where a write
  can be misrouted to a replica, because the write path simply has no
  reference to one. Make this structural, not a convention someone has
  to remember.

- **Special-case read-after-write, deliberately and narrowly, rather
  than routing all reads to the primary.** Blanket primary-only reads
  would defeat the point of the replica. A short per-user marker that
  only promotes the specific requests right after that user's own write
  gets the UX win (no self-inflicted stale read, no false 401) while
  leaving the replica doing most of the read work for everyone else.

- **Know, explicitly, which writes the read-after-write fix covers, and
  treat the rest as an accepted stale-read window.** Every write that
  does not set the marker (Drops here) is one where the author's own
  next read can still be served stale. Decide this per write based on
  how jarring that staleness would be to the person who just acted, not
  by trying to cover every write by default.

- **Lag is a property of the replication topology, not something the
  app can tune away per request.** If a workload needs a hard guarantee
  that every read sees every prior write, that is a case for synchronous
  replication (and its latency cost) or for simply reading from the
  primary, not for a cleverer routing rule on an asynchronous replica.
