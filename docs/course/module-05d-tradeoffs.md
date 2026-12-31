# Module 5d: Should you actually do this? (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are grounded in the real stage-05d Echo repo.

This is the final slice of Module 5, topic 5.5, and the honest payoff of the whole module. We split one service out of Echo (5a), then spent two more stages (5b, 5c) building the resilience and observability the split made necessary. Now we run the monolith and the split side by side, measure what the split actually cost, and decide whether it was worth it. The answer is not "microservices are better." Record from the stage-05d code:

```
git checkout stage-05d-tradeoffs
uv sync
docker compose up -d db
```

The comparison runs both topologies: the monolith (`docker compose up`, with fanout enabled so its feed is precomputed like the split's) and the split (the `microservices` profile from 5a-5c). The captured run is in `docs/stages/stage-05d-findings.md`, the reasoning in `docs/stages/stage-05d-tradeoffs.md`.

Slice target: about 40 minutes, one topic. This one is more discussion than demo.

---

## 5.5 Should you actually do this? The honest case for and against (40 min)

**Goal:** the learner can argue both sides of a split on real numbers and apply a decision rubric, and leaves believing a well-scaled modular monolith is often the right permanent answer.

**Cold open:** "We built microservices. The temptation now is to tell you that was the destination, that this is what grown-up systems look like. I am going to tell you the opposite. We are going to measure exactly what the split cost, and then argue honestly about whether we should have done it at all. Most teams reach for this too early."

**Outline**
- The case FOR the split: the feed fan-out is the one piece of Echo whose load profile genuinely differs from the rest, read-heavy and independently scalable. Making it a separate service lets it scale, deploy, and fail on its own schedule. At larger organizations, service boundaries also map to team ownership, which is Conway's law: your architecture tends to mirror your org chart, and sometimes you split a service so a team can own it end to end.
- The case AGAINST, argued on Echo's own measured numbers:
  - Latency: the split's feed read is about three times slower than the monolith's, roughly 1.95ms median in the monolith versus 5.64ms through the split, because the split pays a gateway hop plus an HTTP hydrate call from feed-svc back to posts-core that the monolith did as an in-process query. Every cross-service call is a network cost you did not have before.
  - New failure modes you had to pay to tolerate: 5b's timeout and circuit breaker existed only because a synchronous cross-service call can hang; 5c's gateway, discovery, and tracing existed only because a split system is otherwise un-debuggable and has no single entrypoint. That work is a tax the split levied, not a feature it delivered.
  - A single database transaction became a saga: in the monolith, a post and its timeline update could be one atomic transaction; across services (5a) it became an eventual-consistency outbox saga with its own crash windows.
  - Operational surface: the monolith needs four pieces for a working feed (app, worker, database, redis); the split needs seven (gateway, posts-core, posts-core-relay, feed-svc, feed-worker, redis, database). More deployables, more stores, more to monitor.
- The synthesis, which is the thesis of the whole course: a well-scaled modular monolith, exactly what Module 4 built (replicas, caching, queues, concurrency control, sharding, all in one deployable), is often the right permanent answer. You reach for a split only for the specific component whose scaling or deploy cadence or team ownership genuinely diverges, and only after you have actually pushed the monolith and hit a real wall. Module 4 was that pushing; Module 5 split exactly one piece and paid for it in latency and operational surface.
- The anti-goals, named: cargo-culting (adopting microservices because big companies do), and microservices-as-destination (treating decomposition as the goal rather than a context-dependent tradeoff). Both are how teams end up with a distributed system that has all of the costs and none of the justification.

**On screen / demo steps**
1. Run the comparison (findings Part 1 and 2): warm the same one-post feed on both topologies, then time a warmed `GET /feed` many times on each. Show the monolith at roughly 1.95ms median and the split at roughly 5.64ms through the gateway, and say what the extra ~3.7ms is: the gateway proxy hop plus feed-svc's HTTP hydrate call to posts-core. The exact milliseconds vary by machine; the shape, a split adds a network hop, does not.
2. Show the operational-surface count (findings Part 3): four pieces for the monolith's feed versus seven for the split, and point at 5b and 5c as the work those extra pieces forced.
3. Walk the decision rubric from `docs/stages/stage-05d-tradeoffs.md`: split a component out when its scaling needs diverge, its deploy cadence or team ownership diverges, AND you have already scaled the monolith and hit a wall. Do not split for tidiness, for a resume, or before a concrete problem demands it. Each cross-service call you add is a latency cost and a failure mode you then have to invest to tolerate.
4. Close the module honestly: the feed split was worth building here because the fan-out genuinely benefits from independent scaling, and because it let us teach the whole microservices toolkit on one real seam. For most of Echo, and most real apps at this size, the modular monolith from Module 4 is the answer.

**Takeaway:** a split buys independent scaling, deployment, and failure for the one component that needs it, and charges real latency (measured here at about 3x on the feed read), a larger operational surface (four pieces to seven), new failure modes you must build timeouts and breakers and tracing to tolerate, and the loss of the single-transaction guarantee. A well-scaled modular monolith is often the right permanent answer; split only the diverging piece, and only after pushing the monolith first.

**Quick checks**
- Recall: name two concrete costs the split added that the monolith did not have, using the measured numbers.
- Why: why did stages 5b (circuit breaker) and 5c (tracing) have to exist at all, and what does that say about the cost of a split?
- Diagnose: a team proposes breaking their healthy monolith into eight services because it feels more scalable, though they have not hit any capacity wall. Which anti-goal is this, and what would you tell them to do first?

---

## Module 5d consolidation quiz (end of slice)

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. The case FOR splitting the feed is that it is the one piece whose ____ profile diverges from the rest, so it can scale, deploy, and ____ independently.
2. Architecture tending to mirror the org chart is ____ 's law; service boundaries sometimes map to ____ ownership.
3. Measured on Echo, the split's feed read was about ____ x slower than the monolith's (roughly 1.95ms vs 5.64ms median), because it pays a ____ hop plus an HTTP ____ call the monolith did in-process.
4. Stage 5b's timeout and circuit breaker, and 5c's gateway/discovery/tracing, were a ____ the split levied, not features it delivered.
5. A single database ____ (post + timeline) became an eventual-consistency ____ once the services were split.
6. The operational surface went from ____ pieces (monolith: app, worker, db, redis) to ____ pieces (the split's services).
7. The synthesis: a well-scaled modular ____ is often the right ____ answer; split only the component whose scaling or ownership ____ , and only after pushing the monolith.
8. The two named anti-goals are ____ (adopting microservices because big companies do) and microservices-as- ____ .
9. Scenario: your feed is read 50x more than anything else in your app and is starting to contend with write traffic on the shared database, and you have already added replicas and caching. Make the case for splitting the feed into its own service, and name the costs you would be signing up for.
10. Scenario: a healthy monolith serving 1000 requests a second with no capacity problems is proposed to be broken into a dozen services "to be ready to scale." Name the anti-goal, explain what the proposal is ignoring about cost, and say what you would measure or push on before considering any split.
