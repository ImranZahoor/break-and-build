# Stage 04e: horizontal database sharding

Every earlier stage assumed one Postgres instance holds every row,
however many replicas read from it (stage 04a) or however many caches
sit in front of it (stage 04b). That assumption runs out at a specific
point: once a single primary can't take any more write throughput, no
amount of read replication or caching helps, because none of it adds
write capacity. The fix is to split the rows across N independent
databases instead of one, so each database only ever has to handle
`1/N` of the writes. This stage builds that split for Echo's `User`/
`Post` rows (`src/echo/sharding.py`), and uses it as the live example
for shard-key selection, the feed join breaking across shards, hot
shards, and resharding.

## Splitting data and choosing a shard key

Sharding means deciding, for every row, which of N databases it lives
in -- and that decision has to be made the same way by every request
that ever touches that row, or the row becomes unreachable. The decision
is made on a shard key: some column (or derived value) every relevant
row carries, run through a routing function that maps it to a shard
index. Echo's shard key is the user id. `ShardRouter.shard_index_for`
(`sharding.py`) hashes a user id onto a consistent-hash ring and returns
the shard that owns it; `Post.author_id` is the column that key comes
from for a post write.

The reason the key is the *user* id, not the *post* id, is co-location:
every row that a request needs together should live on the same shard,
or the request has to ask more than one database. A user's own posts are
read and written as a unit constantly -- "show me this author's own
posts," "write this user's new post" -- so keying by `author_id` means
every post Echo writes lands on the same shard as every other post by
that same author, and a request that only cares about one author's own
data never has to cross a shard boundary. `tests/test_sharding_routing.py`
pins exactly this: a post's shard is `shard_index_for(author_id)`, not
anything to do with the post itself.

A bad shard key is one that forces most requests to ask every shard
instead of one. If Echo had sharded by `post.id` instead of
`author_id`, a single author's posts would scatter essentially randomly
across every shard (consecutive post ids have no relationship to who
wrote them), and even "show me this one author's posts" -- the most
basic read a social app does -- would have to fan out to every shard and
merge, every single time, for a query that a good shard key would have
answered on one database. The cost of a bad shard key isn't abstract: it
is precisely the scatter-gather machinery this stage had to build for
the feed (see below), except paid on every query instead of only the
one query (the feed) that is unavoidably cross-shard no matter which key
is chosen.

## The feed join breaking, and its two resolutions

Picking a good shard key for one access pattern can still break a
different one. `Post` is sharded by `author_id` (co-locating an author
with their own posts); `Follow` is sharded by `follower_id` (co-locating
a follower with their own follow list) -- both reasonable choices on
their own. But the feed query needs both at once: "give me the posts of
everyone *this user* follows." `Follow` rows for one follower live on
one shard (their own); the `Post` rows for the people they follow are
scattered across every shard those authors happen to hash to. No single
`SELECT ... JOIN` can answer that, because a SQL join only ever runs
inside one database, and the two sides of this join now live in
different databases.

This stage resolves it two ways, and deliberately keeps both visible
rather than picking one:

**Scatter-gather (built here, `_scatter_gather_feed` in `social.py`):**
read the follower's followee ids off their own shard (one query), then
ask *every* shard for posts matching those followee ids (N queries, each
over-fetched up to `limit` rows since no shard knows in advance how many
of its rows will survive the global sort), then merge-sort-truncate the
union in Python. This is correct -- `tests/test_sharding_feed.py`'s
`test_scatter_gather_matches_single_db_join` checks it against an
equivalent single-database join over identical rows -- but it costs
`O(shards)` database round trips on every single feed read, which is the
read path's hottest, most frequent query.

**Fan-out-on-write (stage 4c, the production answer):** pay the fan-out
once, at write time, instead of once per read. When a post is created,
push it directly into each current follower's own precomputed timeline
(`queue.py`/`timeline.py`/`worker.py`). A feed read then reads one
follower's own timeline -- one shard, one query, no scatter, no merge --
because the work of figuring out "who needs to see this" already
happened once, at write time, instead of being repeated on every read.
Stage 4c built this before sharding existed, for a different reason (fan-
out-on-read not scaling under load), but it turns out to be exactly the
fix for the cross-shard feed too: a system that has already fanned out
each post to every follower's own timeline never needs a query that spans
more than one shard to read a feed, sharded or not. This is why
fan-out-on-write is named as the real answer here and scatter-gather is
named as the fallback: scatter-gather is what you are stuck with on the
read path if you have not already paid the fan-out cost at write time.

## Data skew and hot shards

Consistent hashing (the ring `_build_ring`/`_lookup` builds, with `V=150`
virtual nodes per shard spreading each shard's share across many small
arcs) balances *keys* evenly across shards -- every shard gets a roughly
even count of distinct user ids landing on it, verified directly by
`test_distribution_roughly_even` and `test_skewed_keys_create_a_hot_shard`'s
key-count assertion. It says nothing about *load* per key. If one key
generates far more rows or far more traffic than other keys -- the same
celebrity/power-user shape as stage 04b's hot-key cache problem, just one
layer lower in the stack -- all of that key's rows and all of that key's
traffic land wholly on whichever single shard it happened to hash to,
because consistent hashing routes an entire key to one shard; it never
splits one key's rows across shards. `test_skewed_keys_create_a_hot_shard`
demonstrates this directly: 3 power users with 5000 rows each, spread
across 1000 ordinary one-row users, still lands a disproportionate share
of total *rows* on whichever shard the power users hashed to, even while
the *keys* themselves distribute fairly. A celebrity account posting at
high volume makes its shard hot in exactly the way it made a cache key
hot in stage 04b -- the underlying problem (one key dominating demand)
is the same, and sharding by key, same as caching by key, cannot fix a
skew that is inherent to the key's own popularity. The fix for a genuinely
hot key isn't a better hash function; it's either giving that one key
disproportionate dedicated capacity, or splitting that key's own data
further by some other dimension (date-ranging one user's posts, for
example) -- a different kind of partitioning on top of the user-id
partitioning this stage does.

## Resharding with consistent hashing

Shard count is not fixed forever; eventually a cluster that started at N
shards needs N+1. How much data has to move when that happens is the
entire reason this stage uses consistent hashing instead of the naive
`key % n`. Under naive modulo routing, changing `n` changes nearly every
key's remainder -- `17 % 3 == 2` but `17 % 4 == 1` -- so adding one shard
reshuffles almost the entire dataset, which in practice means a
resharding event becomes a full data migration, not an incremental one.
Under consistent hashing, a key only moves if it happens to fall into one
of the new shard's ring arcs; every other key's nearest ring point is
unaffected by a shard being added or removed elsewhere on the ring. With
N shards growing to N+1, the new shard claims roughly `1/(N+1)` of the
ring's arcs, so roughly `1/(N+1)` of keys move and the rest stay exactly
where they were. `test_adding_a_shard_moves_bounded_keys_consistent_vs_modulo`
pins this directly: going from 4 to 5 shards moves under 35% of keys
under consistent hashing (close to the theoretical 20%) against over 70%
under modulo, over the same 10,000-key sample.

Virtual nodes (`V = 150` per shard in `_build_ring`) are what make that
bound hold up in practice rather than just in theory. Hashing each shard
exactly once would give it one single arc of the ring, and one arc's
share of a circle is a matter of luck, not design -- some shards would
end up with much larger arcs than others purely from where their one
hash happened to land, and resharding would move an unpredictable,
potentially large chunk of unrelated keys along with the actual intended
share. Hashing each shard `V` times instead gives it `V` separate, small
arcs scattered around the ring, so its total share converges to a fair
`1/N` as `V` grows (the law of large numbers over many small, independent
pieces instead of one big one), and adding a shard only steals arcs away
from the ring at the many small points its own `V` virtual nodes land on,
not from one contiguous chunk that might have belonged mostly to one
unlucky neighbor.

## Decision rules

- **Shard by whatever column the hottest access pattern reads and writes
  together.** Echo shards by `author_id` because "this author's own
  posts" is the pattern the write path and the single-post read path both
  care about; a different app with a different hot pattern should pick
  its shard key the same way, not by habit or by whatever column happens
  to be the primary key.

- **Expect at least one query to not fit the chosen shard key, and decide
  up front whether to pay its cost on every read (scatter-gather) or once
  per write (fan-out-on-write).** The feed is that query here. Scattering
  on every read is the easier thing to build and the worse thing to run
  at scale; paying the cost once at write time (already built in stage
  4c) is the better production answer whenever the read is far more
  frequent than the write, which a social feed always is.

- **Don't mistake "keys are balanced" for "load is balanced."** Consistent
  hashing's guarantee is about key distribution, not request or row
  volume per key. A single disproportionately active key still needs its
  own mitigation (more capacity for its shard, or further partitioning
  that key's own data), the same way a hot cache key needed its own
  mitigation in stage 04b.

- **Use consistent hashing, not modulo, whenever the shard count might
  ever change.** The entire point of the ring is bounding resharding cost
  to roughly the new shard's fair share of keys; modulo routing has no
  such bound and turns every resharding event into a near-total data
  migration.

## Known limits

Sharding by user id means there is no cross-shard transaction and no
cross-shard foreign key. A `Post.author_id` foreign key is only ever
enforced against the `users` table on that *same* shard -- which is why
driving this stage's demo honestly required seeding a placeholder `User`
row on each shard for every demo user (see the findings doc's Setup):
`auth.py`'s signup/login routes were not routed by shard in this stage,
only `POST /posts`/`GET /posts/{id}`/`GET /feed` were, so a real user
only exists in the primary's `users` table, and a shard's own `posts`
table can only reference its own shard's `users` table. A production
system sharding users for real would need to either shard the `users`
table itself by the same key, or accept that user-id foreign keys simply
cannot be enforced by the database across shards and must be enforced
(or risked) in application code instead.

`GET /posts/{post_id}` scatters a read across every shard and returns
the first hit, because a bare post id carries no shard information by
itself. Since each shard runs its own independent id sequence, the same
id can legitimately exist on more than one shard at once with completely
different posts behind it -- the findings doc's live run shows exactly
this (`GET /posts/1` returning one particular author's post even though
two other authors' posts also have `id=1` on different shards). A
production system would avoid this either by encoding the shard into the
id itself (a snowflake-style id, or simply `shard_index * offset + local_id`),
or by keeping an explicit `post_id -> shard` lookup, instead of fanning
out and guessing on every single-post read.

The scatter-gather feed is `O(shards)` database round trips per read, by
construction -- every shard has to be asked, because no shard knows in
advance whether it holds any of the posts this particular feed read
needs. Its cursor pagination is also only approximate across shards:
`Post.id` is a per-shard-local sequence, so a single id cursor does not
mark one consistent global position the way it does in the unsharded
feed -- a real cross-shard cursor would need a shard-independent ordering
key (a snowflake id, or an explicit `(created_at, shard, id)` tuple),
which this stage does not build.

Replication is out of scope here and stays per-shard: each shard is one
plain, non-replicated Postgres instance in this stage's compose setup
(unlike the primary's `db`/`db-replica` pair from stage 04a), and nothing
in this stage composes sharding with read replicas -- a production system
wanting both would run stage 04a's primary/replica setup independently
*per shard*, which this stage does not build or test.

Sharding by user id is one partitioning dimension among several, and
this stage only builds that one. It is specifically *hash* partitioning
(a key hashes onto a ring, with no ordering relationship between nearby
keys and nearby shards) rather than *range* partitioning (rows are split
by a key range -- all posts from January on shard 0, February on shard 1,
and so on). Range partitioning makes range-scan queries ("every post
from last week") cheap on one or few shards, at the cost of concentrating
all of the *current* write traffic onto whichever shard owns the current
range (a different, calendar-shaped hot-shard problem); hash partitioning
spreads write traffic evenly but makes range scans scatter across every
shard. Which one is right depends on the dominant query shape, which is
exactly the same shard-key-selection question this stage opened with,
one level up.
