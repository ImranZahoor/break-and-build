# Module 0: Foundations (recording pack)

Format: outline plus exact demo steps. You narrate in your own words from the outline. The demo steps are the exact commands to run and what to show on screen, grounded in the real Echo repo.

Record this module from the stage-01 code. Get there with:

```
git checkout stage-01-monolith
uv sync
docker compose up -d
```

App at http://localhost:8000, Grafana at http://localhost:3002, Prometheus at http://localhost:9090, Locust at http://localhost:8089. Postgres is on host port 5442.

A note on these topics: 0.1 through 0.8 are the theory block, but we anchor every one of them to real Echo code and real queries, not abstract examples. 0.9 is hands on: everyone leaves with a running app.

Module target: about 4.5 hours of video across 9 topics.

---

## 0.1 Follow one request from the browser to the database (25 min)

**Goal:** the learner can name every hop a request takes and point to where time is spent.

**Cold open:** "Before we design anything, let us watch a single request. One click, and we follow it all the way to the database and back."

**Outline**
- A request is not one thing, it is a chain of hops. Name them in order: DNS lookup, TCP connect, TLS handshake, the HTTP request, the web server, the application code, the database query, then all the way back.
- In stage 01 there is no load balancer yet, so the chain is short: browser to the app process to Postgres. We will add hops later and you will feel each one.
- Walk the real path of GET /feed in Echo: the route handler, the follow-graph query, the rows coming back, the JSON response.
- Where does time go. Most of it is usually waiting, not computing: network round trips and the database query. Latency adds up hop by hop.
- Set the frame for the whole course: when something is slow, the question is always "which hop," and you answer it with numbers, not guesses.

**On screen / demo steps**
1. Terminal: `curl -v http://localhost:8000/healthz` and point out the request line, the response status, the timing. This is the simplest possible round trip.
2. Sign up and log in so you have a cookie (see 0.9 for the exact calls), then `curl -v --cookie "echo_session=..." http://localhost:8000/feed` to show a real request with a real response.
3. Open `src/echo/routers/social.py` and show the `get_feed` handler: the query that joins posts to the follow graph. This is the "application code" and "database query" hops in one screen.
4. Open `src/echo/db.py` and show the async engine. Point out that the app talks to Postgres over a connection from a pool. Foreshadow: that pool has a size, and we will fill it in stage 01's load test.

**Takeaway:** a request is a chain of hops, and performance work is about finding which hop is slow.

**Quick checks**
- Recall: name the hops a request takes from the browser to the database in Echo stage 01.
- Why: why is most of a typical request's time spent waiting rather than computing?
- Diagnose: if GET /feed is slow, name two hops you would measure first and why.

---

## 0.2 What we mean by fast, and how we measure it (20 min)

**Goal:** the learner can read p50, p95, p99, and distinguish latency from throughput.

**Cold open:** "Fast is not one number. The average hides the users who are having a bad time. Let me show you the number that does not lie."

**Outline**
- Latency is how long one request takes. Throughput is how many requests per second you can handle. They are different and they trade off.
- The average latency is a trap: a few very slow requests barely move the mean, but they are real users waiting. Use percentiles.
- p50 is the median, the typical request. p95 and p99 are the tail: one in twenty, one in a hundred. The tail is where users churn.
- We will judge every change in this course by what it does to p99 and the error rate under load, not by the average.

**On screen / demo steps**
1. Browser: open the app's own metrics at http://localhost:8000/metrics and search for `http_request_duration_seconds`. Point out that it is a histogram, which is what lets us compute percentiles.
2. Browser: open Grafana at http://localhost:3002, open the dashboard "Echo: requests + saturation", and show the latency panel with p50, p95, p99 lines and the requests-per-second and error-rate panels.
3. Start a small Locust run so the lines move: open http://localhost:8089, start with a handful of users, and watch p50 stay flat while p99 starts to lift. Narrate the gap between them.

**Takeaway:** measure the tail (p95, p99) and the error rate, not the average.

**Quick checks**
- Recall: what is the difference between latency and throughput?
- Why: why do we watch p99 instead of the average response time?
- Diagnose: p50 is 20ms and p99 is 3s under load. In one sentence, what does that tell you about who is suffering?

---

## 0.3 Databases, part 1: tables, indexes, and why a query gets slow (35 min)

**Goal:** the learner can read a query plan and explain why an index turns a scan into a lookup.

**Cold open:** "Most scaling problems are really database problems. So we start here, with why a query that was instant yesterday crawls today."

**Outline**
- Tables and rows, quickly, using Echo's real schema.
- A query with no index does a sequential scan: it reads every row. Fine at a thousand rows, a disaster at ten million.
- An index is a sorted lookup structure. The right index turns "read everything" into "jump straight there."
- Indexes are not free: they cost space and they slow writes, because every insert updates the index too. You add them deliberately.
- Echo's feed query filters by who you follow and orders by time. Show which columns earn an index and why.

**On screen / demo steps**
1. Open `src/echo/models.py` and show the real tables: users, posts, follows, likes, drops, drop_claims. Point out the primary keys and the composite keys on follows and likes.
2. Connect to Postgres: `docker compose exec db psql -U echo -d echo`.
3. Run `EXPLAIN ANALYZE SELECT * FROM posts WHERE author_id = 1 ORDER BY created_at DESC LIMIT 20;` and read the plan out loud. Show whether it is a sequential scan or an index scan, and the actual time.
4. If helpful, create an index live (`CREATE INDEX ... ON posts (author_id, created_at DESC);`) and run the same EXPLAIN again to show the plan change. Then drop it so the repo state is unchanged.

**Takeaway:** an index is a deliberate trade, faster reads for slower writes and more space. Reach for it when a query scans more than it should.

**Quick checks**
- Recall: what does an index let the database avoid doing?
- Why: why do indexes slow down writes?
- Diagnose: EXPLAIN shows a sequential scan over a million rows for a single-user lookup. What do you add, and what does it cost you?

---

## 0.4 Databases, part 2: transactions and isolation levels (30 min)

**Goal:** the learner can explain what a transaction guarantees and why isolation levels exist.

**Cold open:** "A transaction is a promise: all of it happens, or none of it does. Here is why that promise matters, and where it gets subtle."

**Outline**
- A transaction groups several statements so they commit together or roll back together. ACID in plain words.
- Why Echo needs this: signing up writes a user and must not half-happen; claiming a Drop reads a count and writes a claim.
- Isolation levels are about what one transaction can see of another that is still in flight. Name read committed (the Postgres default) and repeatable read, intuitively.
- Preview the trap we will hit later: the naive Drops claim reads a count and then writes, and under concurrency two claimants can both read the same count. That is a race, and it is left in on purpose for a later module.

**On screen / demo steps**
1. Open `src/echo/routers/auth.py` and show the signup commit wrapped so a duplicate username rolls back cleanly rather than leaving a half-written row.
2. Open `src/echo/routers/drops.py` and show `claim_drop`: read claimed_count, compare to capacity, insert, increment. Say plainly that this is a check-then-act with no lock, and that it is the teaching payload for the later races module.
3. Optional live demo of isolation: open two `psql` sessions, `BEGIN` in both, update the same drop row's count in one without committing, and show what the other session sees before and after commit. This makes "isolation" concrete.

**Takeaway:** transactions make a group of writes atomic; isolation levels decide what concurrent transactions see of each other.

**Quick checks**
- Recall: what are the two outcomes a transaction guarantees?
- Why: why does Echo wrap signup in a transaction?
- Diagnose: two users claim the last Drop seat at the same instant and both succeed. Which property did the naive code fail to provide?

---

## 0.5 Databases, part 3: a first look at replication and partitioning (25 min)

**Goal:** the learner can describe replication and partitioning at a high level and say what each one buys.

**Cold open:** "One database box has a ceiling. There are two ways out, and we will use both later. Here is the map before we drive it."

**Outline**
- Replication: copies of the data on more than one machine. A primary takes writes, replicas serve reads. This spreads read load and survives a machine dying.
- The catch, previewed: a replica can lag behind the primary, so you can read your own write and not see it. We will hit this exact problem in the data-tier module.
- Partitioning, or sharding: splitting the data across machines so no one machine holds it all. This spreads write load and storage.
- The catch, previewed: a query that used to touch one machine now has to gather from many, and choosing the split key is the whole game.
- This is a map, not a destination. We are not building either yet. We are naming where the single database stops being enough.

**On screen / demo steps**
1. Whiteboard or slide: one primary, two replicas, writes to the primary, reads fanned to replicas. Mark the lag arrow.
2. Whiteboard or slide: one table split across three shards by user id, and a query that now has to ask all three.
3. Point back at Echo's current compose: one `db` service. Say "today there is exactly one, and that is the thing these two techniques eventually replace."

**Takeaway:** replication spreads reads and adds redundancy; partitioning spreads writes and storage. Both add a new problem, and we will meet those problems with real code later.

**Quick checks**
- Recall: what does replication spread, and what does partitioning spread?
- Why: why might you read your own write and not see it on a replica?
- Diagnose: your database is out of write capacity, not read capacity. Which of the two techniques helps, and which does not?

---

## 0.6 Sizing the system on the back of an envelope (30 min)

**Goal:** the learner can turn "how big is this" into rough QPS, storage, and a read-to-write ratio.

**Cold open:** "Before you design, you estimate. Not to be exact, to be in the right order of magnitude. Let me size Echo on the back of an envelope."

**Outline**
- Why estimate: the right architecture for a hundred users is wrong for ten million, and the only way to know which you are building is to put numbers on it.
- The three numbers that matter most: requests per second, storage growth, and the read-to-write ratio.
- Work Echo's numbers out loud. Pick a user count, a posting rate, a feed-reading rate. Derive peak QPS from daily actions. Derive storage from posts plus images per day.
- The read-to-write ratio is the punchline: a feed app reads far more than it writes, which tells you where to spend effort (reads, caching, replicas) long before you write a line.

**On screen / demo steps**
1. Slide or spreadsheet: start from an assumption, for example 1 million users, 10 percent active daily, each reading the feed 20 times and posting twice.
2. Compute daily reads and writes, convert to average QPS (divide by 86,400 seconds), then multiply by a peak factor to get peak QPS.
3. Compute storage: posts per day times average post size, plus images per day times average image size, times a year.
4. State the read-to-write ratio you derived and say what it implies for where to optimize first.

**Takeaway:** a few minutes of estimation tells you which problem you are actually solving. For Echo, it is a read-heavy system, and that shapes everything after.

**Quick checks**
- Recall: what three numbers do we estimate first?
- Why: why does the read-to-write ratio change the design?
- Diagnose: you estimate 50,000 reads per second and 500 writes per second. Name the first thing you would scale.

---

## 0.7 Making sense of consistency and CAP (25 min)

**Goal:** the learner can explain strong versus eventual consistency and what CAP forces you to choose.

**Cold open:** "Consistency sounds like a yes or no. It is really a dial, and turning it has a cost. Here is the dial in plain language."

**Outline**
- Strong consistency: everyone sees the latest write immediately. Eventual consistency: everyone sees it soon, but not necessarily right now.
- CAP in one honest sentence: when the network between your machines breaks (a partition), you have to choose between staying consistent and staying available. You cannot have both during the break.
- Most real systems are a mix, chosen per feature. Echo examples: you want to see your own post immediately after you make it (read your own writes), but a like count being a second stale is fine.
- Set expectations: we will not be dogmatic. We will pick the weakest consistency that still gives a good experience, because stronger consistency costs latency and availability.

**On screen / demo steps**
1. Slide: the dial from strong to eventual, with the cost labeled underneath (latency and availability go up as you demand more consistency).
2. Slide: two Echo features side by side. "My own post appears right away" wants read-your-writes. "The like count" tolerates a little staleness. Same app, two different choices.
3. Point forward: "when we add read replicas later, read-your-writes is exactly the promise that breaks, and we will fix it on purpose."

**Takeaway:** consistency is a dial with a cost. Choose the weakest setting that still feels right for each feature.

**Quick checks**
- Recall: what is the difference between strong and eventual consistency?
- Why: what does CAP force you to give up during a network partition?
- Diagnose: for a like count, which consistency would you pick and why?

---

## 0.8 How we will work: measure, find the bottleneck, fix it, repeat (20 min)

**Goal:** the learner internalizes the loop that every later stage follows.

**Cold open:** "Here is the method for the entire course. It is a loop, and it keeps us honest. We never guess at a fix."

**Outline**
- The loop: load-test until something breaks, read the metrics to find which resource gave out, fix exactly that one thing, name the tradeoff you just bought, then load-test again.
- The rule that goes with it: requirements and measurements drive the architecture, not the other way around. We do not add Kafka because it is cool. We add a thing because a measured problem demanded it.
- Preview the loop with stage 01's real result, which the class will produce in Module 1: load it up, and the first wall is the connection pool, not CPU. We did not predict that, we measured it.
- Introduce the tradeoff ledger: every fix gets one line, what we gained, what we paid, and when we would not do it. By the end of the course that ledger is the real artifact.

**On screen / demo steps**
1. Slide: the five-step loop, measure, diagnose, fix one thing, name the tradeoff, repeat.
2. Open `docs/stages/stage-01-findings.md` and show that the first wall was the SQLAlchemy connection pool filling up, with the real error, not a guess.
3. Show the one-line tradeoff-ledger format you will use throughout, and write the first entry live as a template.

**Takeaway:** measure, find the real bottleneck, fix that one thing, name what it cost. Repeat. Requirements drive architecture.

**Quick checks**
- Recall: what are the five steps of the loop?
- Why: why do we name the tradeoff instead of just celebrating the fix?
- Diagnose: a load test slows down. What do you do before touching any code?

---

## 0.9 Meet Echo, and get the first version running (50 min)

**Goal:** everyone leaves with Echo v1 running locally and has touched every endpoint.

**Cold open:** "Enough slides. Let us get Echo running on your machine and poke every part of it, so that from here on, everything we break is real."

**Outline**
- What Echo is: a small social-feed app, auth, posts with an image, follows, a feed, likes, and a limited-capacity Drop. One process, one database, on purpose.
- Walk the code tree so the learner has a map: where the app starts, where the routes live, where the data model is, where the deliberate assumptions live.
- Run it, then exercise it end to end: sign up, log in, post, follow, read the feed, like, claim a Drop.
- Name the three deliberate assumptions out loud (in-process sessions, local-disk media, naive Drops claim) and say which later module replaces each. This sets up the whole arc.
- Open Grafana so the learner sees the instrument panel they will stare at for the rest of the course.

**On screen / demo steps**
1. `git checkout stage-01-monolith` so the class is on the v1 code.
2. `uv sync` to install, then `docker compose up -d` to bring up the five containers. Run `docker compose ps` and show all five healthy.
3. `curl http://localhost:8000/healthz` returns `{"status":"ok"}`.
4. Walk the tree: `src/echo/main.py` (app factory and where routers register), `src/echo/routers/` (auth, posts, social, drops), `src/echo/models.py` (the tables), `src/echo/sessions.py` and `src/echo/media.py` (the two in-process assumptions), `src/echo/routers/drops.py` (the naive claim).
5. Exercise the app with curl, in order:
   - Sign up: `curl -X POST http://localhost:8000/auth/signup -H 'content-type: application/json' -d '{"username":"mia","password":"secret123"}'`
   - Log in and keep the cookie: `curl -c cookies.txt -X POST http://localhost:8000/auth/login -H 'content-type: application/json' -d '{"username":"mia","password":"secret123"}'`
   - Who am I: `curl -b cookies.txt http://localhost:8000/me`
   - Post: `curl -b cookies.txt -X POST http://localhost:8000/posts -F 'body=hello world'`
   - Feed: `curl -b cookies.txt http://localhost:8000/feed`
6. Open Grafana at http://localhost:3002, open the "Echo: requests + saturation" dashboard, and point out the panels you will live in: requests per second, p50/p95/p99 latency, error rate.
7. Close by naming the three deliberate assumptions and pointing at the module that fixes each one, so the learner knows where the road goes.

**Takeaway:** this is the real system we will evolve. Every break from here on is a real break in running code, not a slide.

**Quick checks**
- Recall: name the five services `docker compose up` starts.
- Why: why does v1 keep sessions in memory and media on local disk if we know they will not scale?
- Diagnose: you log in, then GET /me returns 401. In stage 01 with one instance, name one thing you would check.

---

## Module 0 consolidation quiz (end of module)

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. Order these hops for a stage-01 Echo request: HTTP request, database query, TCP connect, application code, DNS lookup.
2. Latency is ____ ; throughput is ____ .
3. True or false: raising the average response time target is a good way to protect the slowest users. (False, explain.)
4. An index makes reads faster and makes ____ slower.
5. A transaction guarantees that a group of writes is ____ .
6. Replication spreads ____ ; partitioning spreads ____ .
7. For Echo, is the system read-heavy or write-heavy, and what does that imply for where you optimize first?
8. Strong consistency costs you ____ and ____ during a network partition.
9. Scenario: a load test shows p50 flat at 25ms and p99 climbing to 4s with a rising error rate. Walk through the first three steps of the loop you would run. (Model answer: do not guess; read the metrics to find the saturated resource; form one hypothesis; change one thing; re-test.)
10. Scenario: before writing any code for a new feature, your estimate says 40,000 reads per second and 400 writes per second. Name the first architectural lever you would reach for and the one you would not, and why.
