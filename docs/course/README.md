# Course index: Build It, Break It, Scale It

This is the map of the course. Echo is one app, grown one stage at a time under deliberate load. Each stage breaks under a load test, the break is diagnosed with real metrics, fixed, and the tradeoff named. The full design and rationale live in [`docs/2026-12-07-practical-system-design-course-design.md`](../2026-12-07-practical-system-design-course-design.md).

Each module has three things:
- a **recording pack** in `docs/course/` (the outline you narrate from, plus exact demo steps grounded in the real repo),
- a **stage tag** in git you check out to record from that stage's code (`git checkout <tag>`),
- and two **stage docs** in `docs/stages/`: the lesson (the reasoning and decision rules) and the findings (the captured load-test runs that are the demo evidence).

The pedagogy is the same every stage: build, load-test until it breaks, diagnose, fix, name the tradeoff.

## Modules

| Module | Recording pack | Stage tag | Stage docs (lesson / findings) |
|---|---|---|---|
| 0 Foundations | [module-00-foundations.md](module-00-foundations.md) | (theory, no stage code) | -- |
| 1 Monolith | [module-01-monolith.md](module-01-monolith.md) | `stage-01-monolith` | [lesson](../stages/stage-01-monolith.md) / [findings](../stages/stage-01-findings.md) |
| 2 Vertical scaling | [module-02-vertical.md](module-02-vertical.md) | `stage-02-vertical` | [lesson](../stages/stage-02-vertical.md) / [findings](../stages/stage-02-findings.md) |
| 3 Horizontal scaling | [module-03-horizontal.md](module-03-horizontal.md) | `stage-03-horizontal` | [lesson](../stages/stage-03-horizontal.md) / [findings](../stages/stage-03-findings.md) |
| 4a Read replicas | [module-04a-replicas.md](module-04a-replicas.md) | `stage-04a-replicas` | [lesson](../stages/stage-04a-replicas.md) / [findings](../stages/stage-04a-findings.md) |
| 4a.3 Slow query, pool exhaustion | [module-04a3-slow-query.md](module-04a3-slow-query.md) | `stage-04a3-slow-query` | [lesson](../stages/stage-04a3-slow-query.md) / [findings](../stages/stage-04a3-findings.md) |
| 4b Caching | [module-04b-caching.md](module-04b-caching.md) | `stage-04b-caching` | [lesson](../stages/stage-04b-caching.md) / [findings](../stages/stage-04b-findings.md) |
| 4c Queues and async work | [module-04c-queues.md](module-04c-queues.md) | `stage-04c-queues` | [lesson](../stages/stage-04c-queues.md) / [findings](../stages/stage-04c-findings.md) |
| 4d Concurrency (the Drops race) | [module-04d-concurrency.md](module-04d-concurrency.md) | `stage-04d-concurrency` | [lesson](../stages/stage-04d-concurrency.md) / [findings](../stages/stage-04d-findings.md) |
| 4e Sharding | [module-04e-sharding.md](module-04e-sharding.md) | `stage-04e-sharding` | [lesson](../stages/stage-04e-sharding.md) / [findings](../stages/stage-04e-findings.md) |
| 5a Splitting out Feed | upcoming | `stage-05a-split` | [lesson](../stages/stage-05a-split.md) / [findings](../stages/stage-05a-findings.md) |
| 5b Circuit breaker | upcoming | `stage-05b-circuit-breaker` | [lesson](../stages/stage-05b-circuit-breaker.md) / [findings](../stages/stage-05b-findings.md) |
| 5c Finding each other and tracing | upcoming | `stage-05c-plumbing` | [lesson](../stages/stage-05c-plumbing.md) / [findings](../stages/stage-05c-findings.md) |
| 5d Should you actually do this? | upcoming | `stage-05d-tradeoffs` | [lesson](../stages/stage-05d-tradeoffs.md) / [findings](../stages/stage-05d-findings.md) |
| 6 Capstone and interview prep | upcoming | upcoming | upcoming |

Module 4 (the data tier, stages 04a through 04e) is the core of the course.
Module 5 (splitting the monolith into real services, stages 05a through
05d) is complete.

## How each pluggable fix is gated

Most stages add their fix behind a setting that defaults to the pre-stage behavior, so the break stays reproducible for recording and every earlier test keeps passing. The defaults ship as the unfixed or simplest path:

| Stage | Setting | Default | What turning it on does |
|---|---|---|---|
| 3 Horizontal | `SESSION_BACKEND`, `MEDIA_BACKEND` | `memory`, `local` | `redis` sessions and `s3` media make the app stateless across instances |
| 4a Replicas | `REPLICA_DATABASE_URL` | unset | routes read-only endpoints at a streaming replica |
| 4a.3 Slow query | `DB_STATEMENT_TIMEOUT_MS` | `0` | bounds how long a query may hold a pooled connection |
| 4b Caching | `CACHE_ENABLED` | `false` | cache-aside read-through on `GET /posts/{id}`, invalidated on write |
| 4c Queues | `FANOUT_ENABLED` | `false` | fan-out-on-write feed via a Redis Streams worker and the outbox |
| 4d Concurrency | `DROP_CLAIM_STRATEGY` | `naive` | `row_lock` or `atomic` closes the Drops oversell race |
| 4d Distributed lock | `DROP_LOCK_ENABLED` | `false` | a Redis lock with a fencing token (standalone teaching helper) |
| 4e Sharding | `SHARD_DATABASE_URLS` | `[]` (empty) | shards the user/post keyspace across the listed databases |

With every setting at its default, Echo behaves exactly as it did at stage 01, which is what keeps the test suite a single green run across the whole history.
