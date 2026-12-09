# Module 4a.3: Slow queries and connection pool exhaustion (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are grounded in the real stage-04a.3 Echo repo.

This is the last beat of the 4a group, after read replicas and stale reads. Record it from the stage-04a.3 code:

```
git checkout stage-04a3-slow-query
uv sync
docker compose up -d
```

Beat target: about 25 minutes, one topic.

---

## 4a.3 When one slow query freezes the whole app (25 min)

**Goal:** the learner can explain why a slow query is a connection-pool problem and bound it with a statement timeout.

**Cold open:** "The database is fine. The queries are fine. But one slow query starts running, and within seconds the whole app stops responding, even pages that never touch that query. Let me show you why, and it is not the query, it is the pool."

**Outline**
- The connection pool has a fixed number of connections. A query holds one connection for its entire duration.
- So a slow query holds its connection longer. Enough slow queries at once check out every connection in the pool. Now a brand-new request, even a fast one, cannot get a connection. It waits, then times out. The whole app freezes behind a handful of slow queries.
- This is a shared-resource problem, not a single-endpoint problem. The slow query starves everyone, including unrelated endpoints.
- The fix is to bound how long a query may run. A statement timeout tells Postgres to cancel a query that runs past the bound and return its connection to the pool. You trade a few cancelled slow queries for keeping the app alive.
- The honest limit: a timeout is a blast-radius limiter, not a cure. It stops one slow query from freezing everything, but it does not make the query fast. The real fix for a genuinely slow query is to make it fast or move it off the request path.
- One subtle point worth teaching: a statement timeout bounds the server-side execution of a query. It does not help with slowness that is not the query executing, like network latency delivering the result. Know which kind of slow you have.

**On screen / demo steps**
1. Introduce the tool: Toxiproxy sits between the app and Postgres and can inject faults on demand. Show the service in compose and the admin API on port 8474, the proxied listener on 5444. The default app does not route through it; we point it through only for this demo.
2. Show the break through the real app. Point the app's database traffic through Toxiproxy, inject a latency toxic so queries are slow, then drive concurrent load past the pool size (a concurrent curl loop or Locust). Show that fast endpoints like the feed and even an unrelated signup start failing with pool-timeout errors, while a health check that touches no database stays fine. Open `docs/stages/stage-04a3-findings.md` for the captured run.
3. Make the distinction explicit: the latency toxic delays bytes after Postgres already finished the query, so a statement timeout would not fire against it. For the fix demo we switch to a genuinely slow server-side query, a real lock, which is the kind a statement timeout actually cancels.
4. Show the fix: set `DB_STATEMENT_TIMEOUT_MS` to a bound (for example 2000), repeat the stuck-query scenario, and show that the stuck request is cancelled quickly and the pool recovers, so the unrelated signup now succeeds where it timed out before. Show the setting in `src/echo/config.py` and `src/echo/db.py` and that it defaults to off.

**Takeaway:** a slow query is a pool problem, because it holds a connection the whole time it runs, and enough of them starve everyone. Bound query time with a statement timeout to limit the blast radius, and remember that is a limiter, not a cure for a slow query.

**Quick checks**
- Recall: what does a query hold for its entire duration?
- Why: why does one slow query affect fast, unrelated endpoints?
- Diagnose: the app freezes under load, CPU is low, and the logs show pool-timeout errors. What is happening, and what is the bound that limits it?

---

## Beat quick quiz

1. A query holds a ____ from the pool for its entire duration.
2. True or false: a slow query on one endpoint only affects that endpoint. (False, explain.)
3. A statement timeout cancels a query that runs past the bound and returns its ____ to the pool.
4. A statement timeout is a blast-radius ____ , not a cure for a slow query.
5. Scenario: under load the app stops responding, CPU is low, and you see connection-pool timeout errors. Walk through why one slow query can cause this and the two moves you would make (bound the query, and get the slow work off the request path).
