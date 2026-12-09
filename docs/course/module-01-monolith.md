# Module 1: Monolith baseline (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are the exact commands to run and what to show, grounded in the real stage-01 Echo repo.

Record this module from the stage-01 code:

```
git checkout stage-01-monolith
uv sync
docker compose up -d
```

App at http://localhost:8000, Grafana at http://localhost:3002, Locust at http://localhost:8089. This is the first hands-on module: we build up the one-process app, understand its shape, add the Drops feature, then load-test it until the first real wall appears.

Module target: about 2 hours of video across 5 topics.

---

## 1.1 Why starting with a single app is the right call (15 min)

**Goal:** the learner can defend starting with a monolith instead of microservices.

**Cold open:** "Everyone wants to start with microservices. We are going to start with one process on purpose, and I will show you why that is the senior move, not the lazy one."

**Outline**
- A monolith is one deployable process. For Echo it is one FastAPI app and one Postgres. That is the whole system today.
- Why start here: you do not have the problems microservices solve yet. You have no team-scaling problem, no independent-deploy problem, and no part of the system under wildly different load. You have no users.
- Microservices trade a local method call for a network call, a transaction for a saga, and one deploy for many. You pay all of that up front, for problems you do not have.
- The honest rule: earn each piece of complexity with a measured problem. A well-built monolith scales a very long way, and we are going to take it there before we split anything.
- Senior note: the goal of this course is judgment. Knowing when not to reach for the distributed tool is most of that judgment.

**On screen / demo steps**
1. Open `docker-compose.yml` and point out it is one `app` and one `db` (plus the observability tools). One process, one database.
2. Show the `src/echo/` tree so the learner sees the whole system fits on one screen.
3. Contrast on a slide: the same feature as a method call in a monolith versus a network call plus a saga across two services. Name what the second one costs.

**Takeaway:** start with a monolith and earn each piece of complexity with a measured problem. A well-built monolith scales far.

**Quick checks**
- Recall: what is a monolith, in one sentence?
- Why: name two problems microservices solve that a brand-new app does not have.
- Diagnose: a teammate wants to split auth into its own service on day one. Give one question you would ask first.

---

## 1.2 Keeping the code tidy inside one app (30 min)

**Goal:** the learner can organize a monolith so it stays changeable and is ready to split later if needed.

**Cold open:** "One process does not mean one big file. The inside of a good monolith already has the seams you would split along, you just have not cut them."

**Outline**
- Separation of concerns inside one app: routes, the data model, the database access, and cross-cutting pieces like auth and media each live in their own place.
- Echo's layout: `routers/` by feature, `models.py` for the schema, `db.py` for the engine and session, `sessions.py` and `media.py` and `security.py` for the cross-cutting pieces.
- These feature boundaries are the bounded contexts you would split on later. Keeping them clean now is what makes a future split cheap instead of a rewrite.
- The discipline: a router should not reach into another feature's internals. When it needs to, that is a signal about where a seam is.

**On screen / demo steps**
1. Walk `src/echo/routers/`: `auth.py`, `posts.py`, `social.py`, `drops.py`. Each owns one feature's endpoints.
2. Show `src/echo/main.py` where the routers are registered on the app. This is the one place that knows about all of them.
3. Show `models.py`, `db.py`, `sessions.py`, `media.py` and name each one's single responsibility.
4. Point at `routers/social.py` using `current_user` from `sessions.py`: a clean dependency, not reaching into internals. Name that as the pattern.

**Takeaway:** keep clean feature boundaries inside the monolith. They are the seams you would split on later, and keeping them clean keeps that option cheap.

**Quick checks**
- Recall: name three responsibilities that live in their own file in Echo.
- Why: why keep feature boundaries clean even inside a single process?
- Diagnose: the posts router starts reading the sessions dict directly instead of using `current_user`. Why is that a smell?

---

## 1.3 Designing Echo's tables, and adding indexes that earn their keep (35 min)

**Goal:** the learner can design a relational schema for the app and justify each index and key.

**Cold open:** "The data model is the part you least want to get wrong, because everything else leans on it. Let us design Echo's tables and add only the indexes that pay for themselves."

**Outline**
- Walk the entities: users, posts, follows, likes, drops, drop claims. One table each, and the relationships between them.
- Primary keys and composite keys: a follow is uniquely a (follower, followee) pair, a like is a (user, post) pair. That composite primary key is what makes a second identical like or follow a no-op instead of a duplicate. Idempotency for free, from the schema.
- Indexes that earn their keep: the feed reads posts by the people you follow, newest first, so that access pattern is what decides which index is worth its write cost. Add indexes for the queries you actually run, not speculatively.
- The rule from Module 0 applied: an index is a trade. Design them from the real access patterns.

**On screen / demo steps**
1. Open `src/echo/models.py` and walk each table. Point out the composite primary keys on `Follow`, `Like`, and `DropClaim`.
2. Show the Alembic migration `alembic/versions/0001_initial...` that creates these tables, so the learner sees schema as versioned, not ad hoc.
3. Connect and show a real plan for the feed-style access:
   ```
   docker compose exec db psql -U echo -d echo
   EXPLAIN ANALYZE SELECT * FROM posts WHERE author_id = 1 ORDER BY created_at DESC LIMIT 20;
   ```
4. Demonstrate idempotency from the schema: insert the same like twice in psql and show the second one fails on the composite primary key.

**Takeaway:** design the schema from real access patterns. Composite keys give you idempotency for free, and indexes are a deliberate trade you make for the queries you actually run.

**Quick checks**
- Recall: what makes a second identical like a no-op in Echo?
- Why: why index for the feed query but not for every column?
- Diagnose: you are tempted to add five indexes "to be safe." What question decides which ones to keep?

---

## 1.4 Adding Drops, our limited-capacity feature (20 min)

**Goal:** the learner can implement a limited-capacity claim and can see the race that is deliberately left in it.

**Cold open:** "Now we add a feature that will come back to bite us on purpose. A Drop is a limited number of seats, and claiming one looks simple. That simplicity is a trap we are setting for a later module."

**Outline**
- What a Drop is: a thing with a capacity and a claimed count. Claiming takes a seat if one is left.
- The naive claim, which is what we build here: read the claimed count, compare it to capacity, and if there is room, insert a claim and increment the count.
- Two guards that are correct even single-threaded: a sold-out Drop returns a conflict, and the same user claiming twice returns a conflict (the composite key again).
- The trap, stated plainly: between the read and the write there is no lock, so two claimants at the same instant can both read the same count and both succeed. That is a lost-update race that can oversell the Drop. We are leaving it in on purpose. It is the teaching payload for the later module on races and locking.

**On screen / demo steps**
1. Open `src/echo/routers/drops.py` and read `claim_drop` out loud: read count, compare, insert, increment. Point at the comment marking it as the deliberately naive check-then-act.
2. Show `Drop` and `DropClaim` in `models.py` (capacity, claimed_count, the composite key on claims).
3. Exercise it with curl: create a small-capacity Drop, claim it sequentially until it is full, then show the sold-out conflict and the already-claimed conflict.
4. Say clearly: single-threaded this is correct. The race only shows up under real concurrency, which is exactly what a later module will demonstrate and fix.

**Takeaway:** the naive check-then-act claim is correct for one claimant at a time and racy under concurrency. We leave the race in on purpose as the setup for the races-and-locking module.

**Quick checks**
- Recall: what two pieces of state define a Drop?
- Why: why does the same-user-claims-twice guard work but the oversell guard does not, under concurrency?
- Diagnose: where exactly in `claim_drop` is the race, between which two steps?

---

## 1.5 Our first load test, and watching the server run out of room (20 min)

**Goal:** the learner runs the first load test, reads the metrics, and finds the real first bottleneck.

**Cold open:** "The app works. Now we find out what it does not survive. We point a load test at it and watch for the first thing that breaks, and I promise it is not what most people guess."

**Outline**
- The method from Module 0, applied for real: load it up, watch the metrics, find the saturated resource, do not guess.
- Run Locust against the single process and ramp the users up. Watch p99 and the error rate on the Grafana dashboard climb.
- Diagnose the break from evidence. The first wall is not CPU or memory. It is the SQLAlchemy connection pool filling up: a small pool of database connections, all checked out, new requests waiting and then timing out.
- A second, related finding: Argon2 password hashing runs on the one event loop, so the auth endpoints are the worst hit under load.
- Name the tradeoff and the next step: a single process has a hard ceiling. That is the launch point for vertical scaling (Module 2) and then horizontal scaling (Module 3). Write the first ledger entry.

**On screen / demo steps**
1. Run the load test headless and let it ramp:
   ```
   docker compose exec locust locust -f /mnt/locust/locustfile.py \
     --host http://app:8000 --headless -u 1000 -r 200 -t 90s
   ```
   or drive it from the Locust UI at http://localhost:8089.
2. Watch Grafana (localhost:3002): p99 latency climbing, the error rate rising. Narrate the break as it happens.
3. Find the cause in the logs:
   ```
   docker compose logs app | grep -i "queuepool\|timeout"
   ```
   and read the real error: the connection pool of size 5 plus overflow 10 is exhausted and requests time out.
4. Open `docs/stages/stage-01-findings.md` and show the written-up numbers (illustrative, from a laptop run): around 1000 users, roughly 7.5 percent errors, p99 up into the tens of seconds, root cause the connection pool, with auth hit hardest.
5. Write the first tradeoff-ledger entry live: what we have (a working monolith), what breaks first (the pool), and what we will try next (more room, then more copies).

**Takeaway:** the first wall was the connection pool, not CPU, and we found it by measuring. One process has a hard ceiling, which is where the next two modules go.

**Quick checks**
- Recall: what was the first resource to give out under load?
- Why: why does a small connection pool cause request timeouts rather than errors right away?
- Diagnose: your load test shows rising p99 and timeouts, CPU at 40 percent. Name the resource you would inspect first and why.

---

## Module 1 consolidation quiz (end of module)

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. A monolith is ____ deployable process.
2. Name two problems microservices solve that a brand-new app does not have.
3. True or false: clean feature boundaries matter only once you plan to split into services. (False, explain.)
4. In Echo, what makes a second identical follow a no-op?
5. An index should be added for the queries you ____ , not speculatively.
6. In the naive Drops claim, the race lives between which two steps?
7. Under the first load test, the first resource to saturate was ____ , not CPU or memory.
8. Scenario: a teammate proposes splitting Echo into five services to "scale." Walk through the two questions you would ask before agreeing, grounded in this module.
9. Scenario: a load test shows p99 climbing into seconds and a rising timeout rate while CPU sits at 35 percent. Describe, in the loop's terms, how you would find the real bottleneck and what you would check first.
10. Scenario: you are asked to make the Drops claim safe under concurrency. Without writing code, name where the fix has to go and why the current structure is unsafe.
