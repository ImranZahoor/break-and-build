# Module 4a: Read replicas and stale reads (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are grounded in the real stage-04a Echo repo.

This is the first slice of Module 4, the data tier. Module 4 is large, so it is recorded in slices that match the code sub-stages. This slice covers read replicas and the stale read they cause. The rest of Module 4 (the slow-query pool exhaustion beat, caching, queues, the concurrency fix for the Drops race, and sharding) comes in later slices.

Record this slice from the stage-04a code:

```
git checkout stage-04a-replicas
uv sync
```

Bring up the stack with the replica. The primary is on host port 5442 and the replica on 5443. Reads go to the replica only when `REPLICA_DATABASE_URL` is set (the compose wiring sets it):

```
docker compose up -d db db-replica app
```

Slice target: about 1 hour across 2 topics.

---

## 4a.1 Adding read replicas to take the read load (30 min)

**Goal:** the learner can add a read replica and route reads to it while keeping writes on the primary.

**Cold open:** "Back in Module 0 we estimated that Echo reads far more than it writes. So the database spends most of its time serving reads. Let us take that read load off the primary and put it on a copy."

**Outline**
- The shape of the fix: keep one primary that takes all writes, add a replica that streams a copy of the data and serves reads. Reads spread across the replica, writes stay on the primary.
- This is the replication we previewed in Module 0, now real. The replica follows the primary's write-ahead log and stays a near-live copy.
- Two rules that must hold: writes always go to the primary, never the replica (the replica is read-only), and the routing is opt-in so a single-database setup still works unchanged.
- In Echo this is a read engine alongside the write engine, chosen by a setting. Read-only endpoints like the feed use the read session, every write uses the primary.

**On screen / demo steps**
1. Show the replica in `docker-compose.yml`: the `db-replica` service streaming from `db`, on host port 5443.
2. Prove it is really streaming and really read-only:
   ```
   docker compose exec db psql -U echo -d echo -c "SELECT state, sync_state FROM pg_stat_replication;"
   docker compose exec db-replica psql -U echo -d echo -c "CREATE TABLE should_fail (x int);"
   ```
   The first shows a streaming replica; the second is rejected because the replica is read-only.
3. Show the routing in code: `src/echo/config.py` (`replica_database_url`), `src/echo/db.py` (`build_read_engine`, `get_read_session`), and a read endpoint using the read session (the feed in `src/echo/routers/social.py`). Point out that writes use `get_session` (the primary) and never the read engine.
4. Note the default: with no `REPLICA_DATABASE_URL` set, reads fall back to the primary and nothing changes. The replica is opt-in.

**Takeaway:** add a read replica for a read-heavy app, route reads to it and keep every write on the primary, and make the routing opt-in so single-database setups are unchanged.

**Quick checks**
- Recall: what does the primary do, and what does the replica do?
- Why: why must writes never go to the replica?
- Diagnose: your database is pinned on read load, not writes. What do you add, and where do writes still go?

---

## 4a.2 When your own post is not there yet: reading from a replica (30 min)

**Goal:** the learner can explain replication lag, see the stale read it causes, and fix read-your-writes.

**Cold open:** "We just took reads off the primary. Now watch this. I post something, I reload my feed, and it is not there. Nothing is broken. This is the price of a replica, and it has a name."

**Outline**
- The replica streams asynchronously, so it is a moment behind the primary. That gap is replication lag.
- The break it causes: you write to the primary, then read from the lagging replica before it has caught up, and you miss your own write. Reload and it appears. This is a stale read.
- Why it matters most for your own actions: a feed that is a second stale is usually fine, but not seeing your own post feels broken. That specific case has a specific fix.
- Read-your-writes: route a user's own reads to the primary for a short window right after they write. Everyone else still reads the replica. The primary is authoritative, so the writer always sees their own change.
- Echo does this with a short-lived per-user marker set when you write (sign up, log in, post, follow, like), checked by the read routing. It also covers the auth lookup, so a brand-new user does not get wrongly logged out reading from a replica that has not seen their account yet. The one case still not covered is Drops, which is noted.

**On screen / demo steps**
1. Show the lag directly at the database layer: write to the primary and read from the replica right away.
   ```
   docker compose exec db psql -U echo -d echo -c "INSERT INTO posts (author_id, body, created_at) VALUES (1, 'lag demo', now());"
   docker compose exec db-replica psql -U echo -d echo -c "SELECT count(*) FROM posts WHERE body = 'lag demo';"
   ```
   On a fast local replica you may need to read immediately, or widen the window. Open `docs/stages/stage-04a-findings.md` to show the captured stale read at both the database and HTTP layers.
2. Show the break at the HTTP layer from the findings doc: a follower's feed and a direct GET of a fresh post both miss it while the replica catches up.
3. Show the fix in code: the recent-write marker in `src/echo/sessions.py` (`mark_recent_write` / `wrote_recently`), set by signup, login, post, follow, and like, and consulted by the user-aware read session so the writer reads the primary briefly. Point at `current_user_read` using it, which is what stops the spurious 401 for a brand-new user.
4. Demonstrate the fix: as the author, post then immediately read, and show your own post is there (served by the primary); as a brand-new user, sign up and immediately call `/me` and show a 200, not a 401.

**Takeaway:** a replica lags, so your own fresh read can be stale. Fix read-your-writes by routing the writer's own reads to the primary for a short window, and remember the primary stays the source of truth.

**Quick checks**
- Recall: what is replication lag, in one sentence?
- Why: why is a stale read of your own post worse than a stale like count?
- Diagnose: a user signs up and immediately gets logged out on their first page load, only when a replica is configured. What is happening, and what fixes it?

---

## Module 4a (this slice) consolidation quiz

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. The primary takes ____ ; the replica serves ____ .
2. True or false: it is fine to send some writes to the replica to balance load. (False, explain.)
3. With no replica configured, Echo's reads go to the ____ .
4. Replication lag means the replica is a moment ____ the primary.
5. Read-your-writes routes a user's own fresh reads to the ____ for a short window.
6. The one write path Echo's read-your-writes does not cover yet is ____ .
7. Scenario: after you add a replica, users report that brand-new accounts get logged out on their first page load. Diagnose the root cause and name the fix.
8. Scenario: you route all reads to a replica and the product team complains that people do not see their own posts right after posting. Explain the tradeoff you introduced and the narrowest fix that keeps most reads on the replica.
