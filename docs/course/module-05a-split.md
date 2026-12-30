# Module 5a: The split and the saga (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are grounded in the real stage-05a Echo repo.

This is the first slice of Module 5 (microservices). It covers topics 5.1 and 5.2. The rest of Module 5 (5.3 circuit breaker, 5.4 gateway/discovery/tracing, 5.5 the honest "should you") comes in later slices. The whole module is deliberately modest: we split exactly one service out of Echo, the Feed, and use that one split to teach the mechanics, because the course's position is that a well-scaled modular monolith is often the right permanent answer. Record from the stage-05a code:

```
git checkout stage-05a-split
uv sync
docker compose up -d db
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  build posts-core feed-svc feed-worker gateway posts-core-relay
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  up -d db redis posts-core posts-core-relay feed-svc feed-worker gateway
```

The split runs under the `microservices` compose profile. The gateway is the only published port (8100). The monolith is unchanged: a plain `docker compose up` still runs the single-process Echo. The captured run is in `docs/stages/stage-05a-findings.md`, the reasoning in `docs/stages/stage-05a-split.md`. Note two env vars on posts-core: `SESSION_BACKEND=redis` (shared sessions across services) and `FANOUT_ENABLED=true` (so `POST /posts` writes the outbox row the relay needs).

Slice target: about 1.2 hours across 2 topics.

---

## 5.1 Splitting Echo into separate services (35 min)

**Goal:** the learner can explain what a service split buys and costs, and can trace a request across a gateway and two services.

**Cold open:** "We have spent the whole course making one program faster and more resilient. Now we cut a piece of it off and run it as its own program on its own machine. The first thing you learn is that this is not free, and that is the real lesson of microservices, not the architecture diagram."

**Outline**
- What we split and why: the Feed. Since 4c the feed has been fan-out-on-write, a worker building per-user timelines from post events. That is the one piece of Echo that genuinely benefits from running and scaling independently, so it is the honest thing to extract. Everything else (auth, posts, follows, drops) stays in one service, posts-core.
- The topology: a gateway is the single public entrypoint. It routes GET /feed to the Feed service and everything else to posts-core. posts-core owns Postgres and the social graph; feed-svc owns only the timeline in Redis and never touches the database or the follow graph.
- How a feed read works now: the gateway validates your session and forwards a trusted user id header; feed-svc reads your timeline (just post ids) from Redis, then calls back into posts-core over HTTP to hydrate the post bodies. A read that used to be one in-process query is now a network call to a second service.
- What the split costs, named up front: an extra network hop on every feed read, two deployables instead of one, two datastores, a new failure mode (the feed now depends on two services being up), and the identity problem (how does feed-svc know who you are, when auth lives in posts-core). The answer to the last one is the gateway: it authenticates at the edge and passes a trusted header inward.
- What it buys: the Feed can be scaled, deployed, and fail independently of posting. That is the whole case, and it is a real but narrow benefit.

**On screen / demo steps**
1. Show the topology: `services/gateway/app.py` (routes /feed to feed-svc, else posts-core; validates the echo_session cookie against shared Redis and forwards X-User-Id), `services/feed_svc/app.py` (GET /feed: read timeline, hydrate via posts-core), and that feed-svc imports only `echo.timeline`, never the models or the DB.
2. Bring up the profile and show all five services healthy, with only the gateway published on 8100.
3. Run Part 1 of the findings live through the gateway: sign up U and A, U follows A, A posts, then `GET /feed` for U returns the post hydrated with author_id and body.
   - `curl -s -b cookies_u.txt http://localhost:8100/feed` shows `[{"id":14,"author_id":178,"body":"...","image_url":null}]`.
4. Make the hop visible: the timeline stores only ids; the author_id and body in that response came from feed-svc calling posts-core's `POST /internal/posts:batch`. One feed read, two services touched.

**Takeaway:** splitting a service out gives it independent scaling, deployment, and failure, and in return costs an extra network hop, a second datastore, a new multi-service dependency for every feed read, and an identity problem that the gateway solves by authenticating at the edge and forwarding a trusted header. Split the piece that genuinely needs it, not everything.

**Quick checks**
- Recall: which part of Echo did we split out, and why that one?
- Why: how does feed-svc know which user is asking, when auth lives in posts-core?
- Diagnose: a feed read that was one database query is now slower and can fail when posts-core is down. What did we trade for what?

---

## 5.2 Life without a single database transaction (sagas, and the outbox again) (35 min)

**Goal:** the learner can explain the cross-service dual-write problem and why an outbox plus an idempotent consumer solves it, and can say honestly what a saga adds beyond that.

**Cold open:** "Inside one database, you wrap two writes in a transaction and they both happen or neither does. Across two services with two databases, that transaction does not exist. The write that used to be atomic is now two writes in two stores, and something can fail in between. Here is what that failure looks like, and here is the pattern that survives it."

**Outline**
- The dual-write problem: publishing a post is now two writes, the post in posts-core's Postgres and the timeline entry in feed-svc's Redis, with no shared transaction. There is always a window where one happened and the other did not.
- The naive answer, and why it fails: have posts-core call feed-svc synchronously in the request path. If feed-svc is down, that call is lost, and because you do not want posting to fail just because the feed is slow, you swallow the error. Now the post is committed with no timeline entry and nothing anywhere records that the timeline write still needs to happen. It is lost permanently, silently.
- The fix, which we already built in 4c and now reframe across services: the transactional outbox. posts-core writes the post and an outbox row in one Postgres transaction (atomic, same database). A separate relay process reads unsent outbox rows, resolves the author's followers, and publishes one timeline-write event per follower to a Redis stream, then marks the row sent. feed-svc's worker consumes those events and applies them to timelines.
- Why this survives the outage: the event lives durably on the stream (and in the consumer group's pending list) until a consumer acks it. If the worker is down, the events queue up and are applied when it comes back. The outbox row and the stream entry are the durable record of this still needs to happen that the naive synchronous call had no equivalent of.
- Two properties that make it safe: the relay publishes before marking sent (at-least-once, a crash re-publishes a harmless duplicate rather than losing the event), and the consumer is idempotent (applying the same event twice leaves the timeline unchanged). Recipient resolution lives at the producer (posts-core owns the follow graph), so feed-svc stays graph-free.
- What a saga adds, named not built: a saga is for a multi-step cross-service operation where a later step can fail and an earlier step must be undone, with a compensating action. Echo's timeline apply is append-only and idempotent, so there is nothing to compensate. We teach the outbox and eventual consistency here, and name sagas and compensation as what you reach for when the downstream step is not idempotent and append-only, like a claim that charges a card and must refund on failure.

**On screen / demo steps**
1. Show the real write path in `src/echo/routers/posts.py`: create_post writes the post and the outbox row in one transaction and does NOT call feed-svc. Show the producer relay (`services/posts_core/relay.py`, resolves followers, publishes per-recipient events, publish-then-mark) and the graph-free consumer (`services/feed_svc/worker.py`, idempotent apply).
2. Run the PLANTED break (Part 2 of findings), clearly labeled as a throwaway, not the real code: stop feed-svc, run a script where posts-core calls feed-svc synchronously, and show `synchronous timeline write LOST: ConnectError(...)` with the post committed and nothing to retry it. Say plainly: this path is not in the product; it shows what the outbox exists to prevent.
3. Run the real saga under the same shape of outage (Part 3): stop feed-worker, post through the gateway, show the feed does NOT have the post yet, then show the event sitting durably on the stream:
   - `docker exec break-and-build-redis-1 redis-cli XLEN timeline:writes` and `XRANGE timeline:writes - +` show the `{user_id, post_id}` events waiting.
4. Restart feed-worker and show the feed catches up, hydrated, with no re-post. Back it with `uv run pytest tests/services/test_split_integration.py -v` (empty feed right after the post, populated after the saga runs).

**Takeaway:** across two services the atomic write becomes two writes in two stores with no shared transaction. A naive synchronous call loses the second write silently when the downstream is down. The transactional outbox plus a durable stream plus an idempotent consumer makes the write recoverable: there is always a record that this still needs to happen. A saga with compensation is the next step up, for when the downstream action cannot simply be retried idempotently.

**Quick checks**
- Recall: what two writes does publishing a post become once the Feed is a separate service?
- Why: why does the naive synchronous cross-service call lose the write permanently, while the outbox path does not?
- Diagnose: your feed-worker was down for an hour; after you restart it, the missed posts appear in feeds with no re-posting. What made that possible, and what property of the consumer made replay safe?

---

## Module 5a consolidation quiz (end of slice)

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. We split the ____ out of Echo because it is the one piece that genuinely benefits from independent scaling; everything else stays in the ____ service.
2. The ____ is the single public entrypoint; it authenticates at the edge and forwards a trusted ____ header so feed-svc knows who is asking without touching auth.
3. feed-svc owns only the ____ (in Redis) and never touches the ____ or the social graph; recipient resolution lives at the ____ instead.
4. Across two services the atomic post-plus-timeline write becomes ____ writes in ____ stores with no shared ____ .
5. The naive fix (a synchronous cross-service call) loses the write ____ when the downstream is down, because there is no durable record that it ____ .
6. The real fix writes the post and an ____ row in one database transaction; a ____ publishes the event to a stream; an idempotent ____ applies it.
7. The relay publishes ____ marking the row sent (at-least-once), and the consumer is ____ so a duplicate is harmless.
8. A ____ with ____ is what you need instead when the downstream step cannot simply be retried idempotently, like charging a card.
9. Scenario: a post is committed in posts-core but never appears in any follower's feed, and no error was logged anywhere. Describe the naive design that produces this, and exactly what the outbox + stream design would have retained that this design did not.
10. Scenario: your feed-worker crashes for thirty minutes during a traffic spike. Explain why no post events are lost, where they wait while it is down, and why applying them after restart does not double-post to anyone's timeline.
