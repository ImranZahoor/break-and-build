# Module 4b: Caching (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are grounded in the real stage-04b Echo repo.

This is the caching slice of Module 4. Replicas spread read load across machines; caching removes the read from the database entirely for data that is read far more than it changes. Record from the stage-04b code:

```
git checkout stage-04b-caching
uv sync
docker compose up -d
```

Caching is enabled with `CACHE_ENABLED=true` (reuses Redis; default off). GET /posts/{id} is the cached path; like and unlike invalidate it.

Slice target: about 2.5 hours across 5 topics.

---

## 4b.1 Caching, starting with cache-aside (30 min)

**Goal:** the learner can implement cache-aside and reason about when to cache.

**Cold open:** "A read replica still reads the database, just a different copy of it. Caching does something better for hot data. It does not read the database at all. Let me show you the simplest and most common way to cache."

**Outline**
- Cache-aside, also called lazy loading: on a read, check the cache first. On a hit, return it. On a miss, read the database, store the result in the cache, and return it. The cache fills on demand.
- On a write, invalidate the cached entry so the next read reloads fresh. The key you invalidate must be exactly the key you read.
- Two rules that keep you safe: always have an invalidation story, and never let the cache break the request path. If the cache is down, fall through to the database.
- Cache what is read far more than it changes. A single post read on every page view, with a like count that updates occasionally, is a perfect candidate.

**On screen / demo steps**
1. Show the cache in `src/echo/cache.py`: `get_or_set(key, loader, ttl)` and `invalidate(key)`, and that it is off by default (a no-op cache). Show GET /posts/{id} in `src/echo/routers/posts.py` reading through it and like/unlike in `social.py` invalidating via the shared `post_cache_key` helper.
2. Turn caching on (`CACHE_ENABLED=true`) and show the hit versus miss: the first GET of a post reads the database (about 15ms, one query), the second serves from cache (about 2ms, zero queries). Open `docs/stages/stage-04b-findings.md` for the captured run.
3. Show invalidation: like the post, then read it again and show the new like_count (the cache was invalidated, so it reloaded).
4. Show fail-open: with a broken cache backend the endpoint still returns the post from the database, never a 500.

**Takeaway:** cache-aside checks the cache, falls back to the database on a miss and stores the result, and invalidates on write. Always have an invalidation story, and never let a cache failure break the request path.

**Quick checks**
- Recall: what are the three steps of a cache-aside read on a miss?
- Why: why must the invalidate key match the read key exactly?
- Diagnose: your cache goes down and the whole site returns 500s. What design rule did you break?

---

## 4b.2 Other ways to cache, and when each one fits (25 min)

**Goal:** the learner can compare cache-aside with write-through and write-behind.

**Cold open:** "Cache-aside is the default, but it is not the only pattern. Two others change when the cache gets written, and each buys something different."

**Outline**
- Write-through: every write goes to the cache and the database together, synchronously. The cache is always warm and never stale, but every write pays the cache write too, and you cache things that may never be read.
- Write-behind, or write-back: writes go to the cache first and are flushed to the database later, asynchronously. Fast writes, but you risk losing the not-yet-flushed data if the cache dies, and the database is briefly behind.
- Cache-aside stays the default because it only caches what is actually read and it keeps the database as the source of truth. You reach for write-through when reads must never miss a fresh write, and write-behind when write latency matters more than durability.

**On screen / demo steps**
1. Slide: the three patterns side by side, with the write path drawn for each (aside: write to DB, invalidate cache; through: write to both; behind: write to cache, flush later).
2. Point at Echo: it uses cache-aside, because posts are read far more than written and we want the database authoritative. Name what would change if we used write-through instead.
3. Open `docs/stages/stage-04b-caching.md` to the patterns section.

**Takeaway:** cache-aside caches what is read and keeps the database authoritative; write-through keeps the cache always fresh at a write cost; write-behind makes writes fast at a durability risk. Pick by what the workload needs.

**Quick checks**
- Recall: in write-through, where does a write go?
- Why: why does write-behind risk losing data?
- Diagnose: writes are slow and you can tolerate a short window of possible loss. Which pattern fits?

---

## 4b.3 When a popular key expires and everyone hits the database at once (35 min)

**Goal:** the learner can explain and bound the cache stampede.

**Cold open:** "Here is a failure that only happens to your most popular content. The cache was doing its job perfectly, and then one key expires, and in that instant a thousand requests all miss at once and slam the database together. It is called the thundering herd."

**Outline**
- Cache-aside has a gap: when a hot key expires, every concurrent request misses at the same moment, and every one of them runs the loader and hits the database. The more popular the key, the bigger the herd.
- The fix is single-flight: when many requests miss the same key at once, only one runs the loader and the rest wait for and reuse its result. The database sees one query, not a thousand.
- A related issue is cache inconsistency: if a write updates the database but the cache invalidation fails or races, the cache can serve stale data. The invalidation story from 4b.1 is what keeps this correct.

**On screen / demo steps**
1. Show the stampede at the cache layer: naive cache-aside runs the loader once per concurrent miss (20 calls for 20 requests); the single-flight version runs it once. This is the `tests/test_cache_stampede.py` contrast.
2. Show it live: fire 20 concurrent requests at a post whose cache entry just expired, and show the database sees one transaction, not 20 (see `docs/stages/stage-04b-findings.md`).
3. Show the single-flight code in `cache.py`: a per-key lock plus a re-check of the cache after acquiring the lock, so only the first waiter runs the loader. Note the honest limit: this bounds the herd per app instance; across many instances you would use a shared lock.

**Takeaway:** a hot key expiring makes every concurrent request miss and stampede the database. Single-flight collapses that to one loader call. Keep your invalidation correct so the cache never serves known-stale data.

**Quick checks**
- Recall: what is the thundering herd?
- Why: why does single-flight re-check the cache after taking the lock?
- Diagnose: your database shows a periodic spike of identical queries every few minutes. What is likely happening?

---

## 4b.4 The celebrity problem: one key everybody wants (30 min)

**Goal:** the learner understands why a hot key is not solved by caching alone.

**Cold open:** "Caching fixed the load for ordinary content. But there is one case it does not fix, and it is the most famous content you have. The one post everyone is looking at right now."

**Outline**
- A hot key, or celebrity key, is a single key that a huge share of traffic reads at once: a viral post, a flash-sale item.
- Why caching alone does not solve it: the key is cached, so there is no database load, but every single request for it still lands on the one cache node that holds that key. You moved the hot spot from the database to one cache node, you did not remove it.
- Why sharding does not help either: sharding splits different keys across nodes, but a hot key is one key. All of its traffic still goes to whichever single node owns it.
- The real mitigations, named: replicate the hot key across several cache nodes, or keep a tiny local in-process copy on each app instance so the hot read never leaves the process. Both add complexity and their own staleness. This stage names the problem; it does not build the fix.

**On screen / demo steps**
1. Slide: ordinary keys spread across cache nodes versus one celebrity key hammering a single node. Mark the hot node.
2. Point back at Echo: our per-post cache handles normal posts well, but a single viral post would pin whichever Redis node holds `post:{that id}`.
3. Open `docs/stages/stage-04b-caching.md` to the hot-key section and read the mitigations and why each has a cost.

**Takeaway:** a hot key is one key everyone wants, so caching removes the database load but leaves a single hot node, and sharding cannot split one key. The fixes are local or replicated caches, which trade complexity and staleness for spreading the one hot read.

**Quick checks**
- Recall: what makes a key a hot key?
- Why: why does caching not remove the hot spot for a celebrity key?
- Diagnose: one cache node is pinned at 100 percent while the others are idle, and the database is fine. What is happening?

---

## 4b.5 Two more cache failures: missing keys, and everything expiring at once (25 min)

**Goal:** the learner can mitigate cache penetration and cache avalanche.

**Cold open:** "Two more ways a cache quietly fails. One is a request for something that does not exist. The other is a thousand things expiring at the same second. Both end the same way, with the database getting hit when it should not."

**Outline**
- Cache penetration: a request for a key that does not exist is a miss every time, so it bypasses the cache and hits the database on every attempt. An attacker, or a broken client, can hammer you with requests for ids that will never be found.
- The fix: negative caching. Cache a short-lived not-found marker so repeated requests for the same missing key are answered from the cache, not the database. Keep it short, and make sure a key that later becomes real is served correctly.
- Cache avalanche: a batch of entries written at the same time all get the same TTL and so all expire at the same instant, and the database gets a wall of misses at once.
- The fix: TTL jitter. Add a small random spread to each entry's TTL so a batch does not expire together. Spread the expiries, spread the load.

**On screen / demo steps**
1. Show penetration and its fix: repeatedly request a missing post id and show that without negative caching every request hits the database, and with it the database is hit once within the negative window. Show the marker in `cache.py` (a distinct not-found value) and that it cannot be served as a real post. See the captured run in `docs/stages/stage-04b-findings.md`.
2. Show TTL jitter in `cache.py`: entries get a small randomized spread so they do not expire in lockstep. Explain the avalanche it prevents.

**Takeaway:** negative caching bounds penetration by caching a short-lived not-found marker, and TTL jitter bounds avalanche by spreading expiries so a batch does not all expire at once.

**Quick checks**
- Recall: what is cache penetration?
- Why: why does TTL jitter prevent an avalanche?
- Diagnose: every hour on the hour the database gets a burst of misses. What cache setting would smooth it?

---

## Module 4b consolidation quiz (end of slice)

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. Cache-aside on a miss does three things: ____ , ____ , ____ .
2. On a write you must ____ the cached key so the next read is fresh.
3. Write-through writes to ____ and ____ together; write-behind flushes to the database ____ .
4. The thundering herd happens when a ____ key expires and all concurrent requests miss at once; single-flight bounds it to ____ loader call.
5. A hot key is not solved by caching because every request still lands on the ____ holding it, and sharding cannot split ____ key.
6. Cache penetration is a request for a ____ key; the fix is ____ caching.
7. Cache avalanche is a batch of entries expiring ____ ; the fix is TTL ____ .
8. Scenario: your database gets a periodic spike of identical queries right when a popular post's cache would expire. Name the failure and the fix, and explain why single-flight re-checks the cache after taking the lock.
9. Scenario: one Redis node is pinned while others are idle and the database is healthy, during a viral event. Name the problem, why caching did not prevent it, and two mitigations with their costs.
