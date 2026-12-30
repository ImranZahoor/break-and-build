# Module 4e: Sharding (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are grounded in the real stage-04e Echo repo.

This is the sharding slice of Module 4, and the last of the data tier. Replicas, caching, and queues all kept one primary database as the source of truth. Sharding gives that up: it splits the data itself across several databases, which buys near-unlimited write and storage scale and, in return, breaks the one thing a single database gave you for free, the join. Record from the stage-04e code:

```
git checkout stage-04e-sharding
uv sync
docker compose up -d db db-shard-0 db-shard-1 db-shard-2
```

Sharding is enabled with `SHARD_DATABASE_URLS` set to a JSON list of shard DSNs (empty by default, which means a single database and unchanged behavior). The shards are three plain, non-replicated Postgres instances on ports 5445/5446/5447. Apply the schema to each shard once, then run the app with the shard DSNs set:

```
for port in 5445 5446 5447; do
  DATABASE_URL="postgresql+asyncpg://echo:echo@localhost:${port}/echo" uv run alembic upgrade head
done

DATABASE_URL=postgresql+asyncpg://echo:echo@localhost:5442/echo \
SHARD_DATABASE_URLS='["postgresql+asyncpg://echo:echo@localhost:5445/echo","postgresql+asyncpg://echo:echo@localhost:5446/echo","postgresql+asyncpg://echo:echo@localhost:5447/echo"]' \
uv run uvicorn echo.main:app --port 8010 --app-dir src
```

The captured run is in `docs/stages/stage-04e-findings.md`, the reasoning in `docs/stages/stage-04e-sharding.md`. One honest wrinkle to know before recording: only `POST /posts`, `GET /posts/{id}`, and `GET /feed` are shard-routed in this stage; signup and follows still write to the primary. That asymmetry is not a bug, it is the headline lesson of 4e.1, and the findings doc shows how to seed the follow rows on the right shard to demonstrate the mechanism.

Slice target: about 1.1 hours across 2 topics.

---

## 4e.1 Splitting the data across machines, and picking a good shard key (30 min)

**Goal:** the learner can choose a shard key, explain how routing works, and explain why sharding breaks the feed join and what to do about it.

**Cold open:** "Replicas copied the whole database. Caching copied the hot parts. Both still had one source of truth you could run a join against. Sharding is different. We are going to cut the data into pieces and put each piece on a different machine, and the first thing that happens is that the feed stops working. That break is the whole lesson."

**Outline**
- Sharding splits rows across N independent databases by a shard key. You pick a key, hash it to a shard, and that is where the row lives. Echo shards by user identity: a user, their posts, their follows all hash by the same id so they co-locate.
- How the routing works: a consistent-hash ring (in `sharding.py`) maps a key to a shard deterministically, so the same key always routes to the same shard, and no request has to know where a row is, it recomputes it.
- Choosing the key is the decision that matters. A good key co-locates the data a request needs on one shard. A bad key scatters every request across all shards. Sharding by user id keeps a user's own posts together; it does not keep a user's feed together, because a feed is other people's posts.
- The break: the feed is a join across the follow graph and the posts table. Once those live on different databases, no single SQL join can see both sides. This is the famous consequence of sharding: you lose the join.
- Two resolutions. Scatter-gather: read the follower's followee ids from the follower's own shard, ask every shard for its matching posts, and merge and sort in the application. It works, but it costs a query to every shard on every feed read. The production answer is fan-out-on-write from Module 4c: precompute each follower's feed at write time so the read never crosses a shard at all. Scatter-gather is the honest fallback; fan-out-on-write is what you actually ship.
- A second consequence to name: a bare post id no longer identifies a post, because each shard has its own id sequence, so the same id exists on every shard. Real systems use shard-aware ids.

**On screen / demo steps**
1. Show `sharding.py`: the `ShardRouter`, the consistent-hash ring, `shard_index_for(key)`, and that an empty `SHARD_DATABASE_URLS` means unsharded (the primary for every key, all prior behavior unchanged).
2. Predict then confirm routing (findings Part 1): compute `shard_index_for` for a few user ids, create a post as each user, and show each post landing on exactly the predicted shard and nowhere else:
   - `docker exec break-and-build-db-shard-0-1 psql -U echo -d echo -c "select id, author_id, body from posts order by id;"` (repeat for shard-1, shard-2).
3. Show the id-ambiguity side effect: `curl -s http://localhost:8010/posts/1` returns alice's post even though bob and dave also have a post with `id=1` on their shards. Name the fix (shard-aware ids).
4. Show the feed break live (findings Part 2): eve follows alice, bob, dave (three 204s via the real follow endpoint), then `GET /feed` returns `[]`, because follows were written to the primary while the sharded feed reads the follower's shard, and no single join can span the three post databases anyway.
5. Show the scatter-gather fix: seed eve's follow rows on her shard (the stand-in for routing the follow write), and `GET /feed` now returns dave's, bob's, and alice's posts merged newest-first, from three different shards. Show `_scatter_gather_feed` in `social.py` and read the comment naming fan-out-on-write as the real answer. Back it with `uv run pytest tests/test_sharding_feed.py -v`.

**Takeaway:** sharding splits rows across N databases by a shard key; a good key co-locates what a request needs. It breaks the join, so a feed that spanned shards must either scatter-gather across them at read time or, better, be precomputed by fan-out-on-write so the read never crosses a shard. And a bare auto-increment id stops being a global identifier once every shard has its own sequence.

**Quick checks**
- Recall: what does a shard key decide, and what does Echo shard by?
- Why: why can a single SQL join no longer answer the feed once posts are sharded?
- Diagnose: after sharding, `GET /posts/5` sometimes returns the wrong post. What went wrong, and what is the real fix?

---

## 4e.2 When one shard runs hot, and the pain of moving data around later (35 min)

**Goal:** the learner can explain data skew (a hot shard) and the cost of resharding, and why consistent hashing bounds that cost.

**Cold open:** "Sharding spread the users evenly across the shards. So why is one shard melting while the other two are idle? And when you finally add a shard to relieve it, why does it feel like you have to move the entire dataset? Those two problems, the hot shard and the reshard, are what make sharding something you avoid until you cannot."

**Outline**
- Data skew, the hot shard: sharding balances the number of keys per shard, not the load. A single very active key, a celebrity posting constantly, lands wholly on one shard, because consistent hashing never splits one key across shards. That shard runs hot while the others idle. This is the Module 4b hot-key problem again, now at the shard level.
- Why caching and sharding both fail the celebrity for the same reason: the hot entity is one key, and one key lives in one place. You do not fix a hot shard by adding shards; you fix it by not routing all of one entity's load to one shard (replicate it, or handle it specially).
- Resharding, the pain of moving data later: when you do add a shard, every key that now hashes to the new shard has to physically move there. The question is how many keys move.
- Why consistent hashing matters here: adding the Nth+1 shard under a consistent-hash ring relocates only about 1/(N+1) of keys, the new shard's fair share. Naive modulo routing (`key % n`) relocates almost everything, because changing the modulus changes nearly every key's remainder. That difference is the entire reason consistent hashing exists.

**On screen / demo steps**
1. Show the hot shard (findings Part 3): one user posts 40 extra times, then per-shard row counts show shard 0 holding 42 of 44 rows while the other two hold 1 each, even though the number of authors per shard stayed near-even.
   - `docker exec break-and-build-db-shard-0-1 psql -U echo -d echo -c "select count(*) from posts;"` (42), shard-1 (1), shard-2 (1).
   - Back it at convincing scale: `uv run pytest tests/test_sharding_skew.py -v` (power users with thousands of rows each: keys land fairly, one shard's load still dominates).
2. Make the teaching point explicit: the keys are balanced, the load is not, because a single key is indivisible. Tie it back to the 4b celebrity.
3. Show resharding movement (findings Part 4): grow three shards to four and compare key movement under consistent hashing versus modulo:
   - `uv run python -c "from echo.sharding import keys_moved_fraction, modulo_moved_fraction; print(keys_moved_fraction(3,4,range(10000)), modulo_moved_fraction(3,4,range(10000)))"` shows about 0.23 versus about 0.75.
4. Name the result: consistent hashing bounds the reshard to roughly the new shard's fair share (1/(N+1)); modulo reshuffles the whole dataset. Virtual nodes are what keep the per-shard shares even on the ring.

**Takeaway:** sharding balances keys, not load, so a single hot key makes a hot shard that adding shards will not fix. And resharding moves data: consistent hashing bounds the move to roughly 1/(N+1) of keys, while naive modulo moves almost all of them. Both are why sharding is the scaling tool of last resort, reached for only when replicas, caching, and queues are not enough.

**Quick checks**
- Recall: what does consistent hashing balance across shards, and what does it not?
- Why: why does adding a shard under modulo routing move far more keys than under a consistent-hash ring?
- Diagnose: one shard sits at 100 percent while the others are near idle, and your key distribution across shards is even. What is happening, and does adding a shard fix it?

---

## Module 4e consolidation quiz (end of slice)

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. Sharding splits rows across N ____ databases by a ____ key; Echo shards by ____ identity so a user's posts and follows co-locate.
2. Routing uses a ____ -hash ring so the same key always routes to the same ____ , and no request needs to be told where a row lives.
3. Sharding breaks the ____ : once the follow graph and posts live on different databases, no single SQL statement can span them.
4. The two resolutions for a cross-shard feed are ____ -gather at read time and ____ -on-write (Module 4c) which precomputes the feed so the read never crosses a shard.
5. A bare auto-increment post id stops being a global identifier because each shard has its own ____ , so the real fix is ____ ids.
6. Sharding balances the number of ____ per shard, not the ____ ; a single hot key (a celebrity) lands wholly on ____ shard.
7. Adding a shard under a consistent-hash ring moves about ____ of keys, while naive `key % n` modulo moves nearly ____ .
8. ____ nodes are what keep each shard's share of the ring even.
9. Scenario: your sharded app has one database pinned at 100 percent CPU during a celebrity event while the other shards idle, and the number of users per shard is even. Name the problem, explain why the even user distribution did not prevent it, and say whether adding another shard fixes it and why.
10. Scenario: you need to grow from 4 shards to 5 with minimal downtime. Explain why a modulo-based scheme makes this painful, how consistent hashing bounds the data that must move, and why you would still prefer to have avoided reaching for sharding until replicas, caching, and queues were exhausted.
