# Stage 04a3: slow queries and connection pool exhaustion

Stage 04a split reads onto a replica and stage 04a's follow-up (Task 1/2
of this group) added Toxiproxy for fault injection and a configurable
Postgres statement timeout. This stage ties those two pieces together:
why a slow query is really a connection pool problem, and why a
statement timeout is the fix for the blast radius, not for the slow
query itself.

## Why a slow query is a pool problem

The app's pool (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`, `src/echo/db.py`) is
a fixed number of connections shared by every request the app serves.
A request that needs the database checks a connection out of the pool,
runs its query, and checks the connection back in when the query
returns. For however long that takes, that connection is not available
to anyone else.

Most of Echo's queries are fast enough that this is invisible: check
out, run, check in, all in a few milliseconds. A slow query breaks that
assumption in the most literal way possible -- it holds its connection
for however long it takes, not however long it was expected to take.
Postgres makes no distinction between a connection that is doing useful
work and one that is stuck; from the pool's side both look identical,
a slot that is not coming back yet.

The failure mode this produces does not stay contained to the slow
query. If enough concurrent requests hit something slow at the same
time -- a missing index, a lock wait, a report query someone forgot to
page, a dependency that got slow over the network -- they can occupy
every connection the pool has. Once that happens, every other request
that needs the database, including ones whose own query would have
been instant, has nowhere to go. It waits for a free connection up to
`DB_POOL_TIMEOUT`, then fails with a pool-exhaustion error having never
touched the database at all. `docs/stages/stage-04a3-findings.md` shows
exactly this: `GET /healthz`, which never touches the database, kept
responding in milliseconds throughout, while `GET /feed`, an ordinarily
instant read, and even an unrelated `POST /auth/signup`, started failing
because the pool had nothing left to give them. The slow query is the
cause; the pool exhaustion is what actually takes the app down, and it
takes down work that had nothing to do with the slow query.

## The statement timeout fix, and its tradeoff

`DB_STATEMENT_TIMEOUT_MS` (`src/echo/config.py`, applied in
`src/echo/db.py`'s `_connect_args`) sets Postgres's own
`statement_timeout` on every connection the app opens. Once a query
(including one blocked waiting for a lock) has been running past that
many milliseconds, Postgres cancels it itself and returns an error to
the client. The connection is still perfectly usable afterward; it goes
straight back to the pool instead of staying checked out for however
much longer the query would otherwise have taken. This bound applies
per statement: a transaction that runs several statements is bounded
on each one individually, not on the transaction as a whole or on how
long the connection has been checked out.

The tradeoff is right there in what it does: it does not make the slow
query fast, it kills it. The one request behind that query gets an
error it would not otherwise have gotten. Set the bound too low and
queries that are merely a little slow, not stuck, start failing instead
of just taking a moment longer. Set it too high and it stops being a
meaningful bound at all -- a timeout that is longer than you can afford
to have a connection tied up does not protect the pool from anything.
`docs/stages/stage-04a3-findings.md` shows a genuinely stuck query (a
read blocked on a real table lock) that a statement timeout cannot make
succeed; it still fails every time, because the thing it is waiting on
is real and a timeout does not remove it. What changes is that it fails
in about two seconds instead of staying stuck for the full eleven
seconds the lock was held, and that it lets go of its connection each
time it fails instead of holding on. That difference was enough, in
that same run, for an unrelated signup request to succeed where it had
previously timed out: the pool kept circulating instead of staying
drained.

That is the whole shape of the fix: it is a blast-radius limiter on how
long any one query can hold a connection hostage, not a cure for a query
that is genuinely, correctly, going to take a long time. A query that
needs ten seconds to do its job still needs ten seconds; a statement
timeout set below that just turns a slow request into a failing one,
which is sometimes exactly the trade you want (better one request errors
cleanly than fifteen connections die with it) and sometimes just moves
the pain without fixing anything underneath it.

## The decision rules

- **Bound query time deliberately, not by accident.** Decide what the
  longest acceptable time for a request's database work is, and set
  `DB_STATEMENT_TIMEOUT_MS` to that, rather than leaving it at the
  default of unbounded (0) and discovering the bound only when
  something gets stuck in production.

- **Keep slow work off the request path.** A statement timeout is a
  safety net for queries that are supposed to be fast but occasionally
  aren't; it is not a substitute for moving work that is genuinely slow
  -- a big export, an expensive aggregate, anything that legitimately
  takes seconds -- into a background job, a queue, or a replica built
  for that load, where holding a connection for a while doesn't starve
  requests that have nothing to do with it.

- **Size the pool against expected query time, not against a round
  number.** `DB_POOL_SIZE + DB_MAX_OVERFLOW` connections, each tied up
  for `t` seconds, caps how many such requests the app can serve per
  `t` seconds before everyone else queues behind them. A pool sized for
  queries that take a few milliseconds will fall over fast if the real
  query time is seconds, timeout or no timeout; the timeout only bounds
  how long the fall takes, not whether it happens.

- **A timeout limits blast radius; it does not cure a genuinely slow
  query.** If a query legitimately needs more time than the timeout
  allows, lowering the timeout just turns that request from slow into
  failing. The timeout's job is to stop one stuck or
  unexpectedly-slow query from draining the pool for everyone else, not
  to make slow work finish faster. If queries are routinely hitting the
  bound, that is a signal to fix the query, the index, or the lock
  contention behind it, not to keep raising the number.
