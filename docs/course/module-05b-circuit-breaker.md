# Module 5b: Stopping one slow service from dragging down the rest (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are grounded in the real stage-05b Echo repo.

This is the second slice of Module 5, topic 5.3. In 5a we split the Feed into its own service, which bought independence but also created a new dependency: feed-svc now calls posts-core synchronously to hydrate post bodies. This slice makes that call resilient, so a slow or failing posts-core degrades the feed instead of taking feed-svc down with it. Record from the stage-05b code:

```
git checkout stage-05b-circuit-breaker
uv sync
docker compose up -d db
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  build posts-core feed-svc feed-worker gateway posts-core-relay
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  up -d db redis posts-core posts-core-relay feed-svc feed-worker gateway
```

feed-svc's three new settings default to `HYDRATE_TIMEOUT_SECONDS=2.0`, `BREAKER_FAIL_THRESHOLD=5`, `BREAKER_RESET_SECONDS=10.0`. The captured run is in `docs/stages/stage-05b-findings.md`, the reasoning in `docs/stages/stage-05b-circuit-breaker.md`. One gotcha for the demo: signup/login curls need `-H "Content-Type: application/json"`, or posts-core rejects the body.

Slice target: about 40 minutes, one topic.

---

## 5.3 Stopping one slow service from dragging down the rest (40 min)

**Goal:** the learner can explain why a synchronous cross-service call needs a timeout and a circuit breaker, and can describe the breaker's three states and a degraded fallback.

**Cold open:** "In 5a we made the feed depend on a second service. Now imagine that second service gets slow, not down, just slow. Every feed request waits on it. The waits pile up, your request workers are all stuck, and now your feed service is down too, because of a service that was only slow. One slow dependency became your outage. Here is how you stop that."

**Outline**
- The failure: a synchronous call to a dependency inherits that dependency's latency. If posts-core hangs, feed-svc's request waiting on it hangs too, and under load every worker ends up blocked on the same stuck call. The slow service drags the caller down with it. A down service is easy (the connection refuses instantly); a slow or hung service is the dangerous one.
- Fix part one, the timeout: put a client-side bound on the call. Without one, a hung dependency makes you wait until the OS TCP timeout, minutes away. With a 2-second timeout, a hung posts-core costs feed-svc 2 seconds per request, not forever.
- The timeout alone is not enough: if the dependency keeps failing, every single request still pays the full timeout, and you keep hammering a service that is already struggling. 
- Fix part two, the circuit breaker, three states: closed (calls flow normally, failures counted); open (after enough consecutive failures, stop calling entirely and fail fast, giving the dependency room to recover and sparing every caller the timeout); half-open (after a reset window, let exactly one trial call through, and if it succeeds, close; if it fails, re-open). It is the electrical metaphor: trip the breaker so the fault does not burn the house down, and reset it cautiously.
- Fix part three, the degraded fallback: when the call fails or the breaker is open, return what you do know rather than nothing. feed-svc returns the timeline post ids as stubs (`{"id": N, "degraded": true}`), HTTP 200, instead of a hang or a 500. A partial feed beats a broken one.
- The honest limit: this breaker is in-process, one per feed-svc instance, so each replica learns independently. A fleet-wide breaker or a service mesh is the production step; bulkheads and retry-with-jitter are complementary patterns.

**On screen / demo steps**
1. Show the code: `services/feed_svc/circuit.py` (the three-state breaker, `allow()`/`record_success()`/`record_failure()`), and `services/feed_svc/app.py`'s `get_feed`: the bounded-timeout hydrate call wrapped by `allow()`, `record_success()` on success, `record_failure()` + degraded stubs on `httpx.HTTPError`, and a fast-fail degraded return when the breaker is open.
2. Part 1 healthy baseline: warm a feed through the gateway (signup/login/follow/post, remember the Content-Type header), then `GET /feed` returns the hydrated post fast (~0.03s). This is the comparison point.
3. Part 2 the timeout: FREEZE posts-core with `docker pause break-and-build-posts-core-1` (not stop, so the socket answers but nothing reads, the realistic hung-service shape). `time curl ... /feed` returns `[{"id":17,"degraded":true}]` in ~2.03s, bounded by the timeout, not an indefinite hang. Note the response is still 200, degraded, not an error.
4. Part 3 the breaker trips: read `/feed` repeatedly while frozen. The first five each pay the ~2s timeout; the fifth consecutive failure hits the threshold and opens the breaker; reads six and seven return in under 0.1s. Show feed-svc's logs: the gap between requests collapses from ~2s to under 40ms once the breaker is open, because feed-svc stops even attempting the call.
5. Part 4 recovery: `docker unpause break-and-build-posts-core-1`, wait past the 10s reset window, `GET /feed` again. The first read is the half-open trial, it succeeds, the breaker closes, and the feed is fully hydrated again, fast, with no manual reset. Back it with `uv run pytest tests/services/test_circuit_breaker.py tests/services/test_feed_svc_degraded.py -v`.
6. Name the gateway nuance honestly: the gateway's auth still worked throughout because it validates the session against Redis directly, independent of posts-core; the breaker protects specifically feed-svc's hydrate dependency, and the gateway has no breaker for its own other routes.

**Takeaway:** a synchronous call to a dependency that might be slow needs a client-side timeout, or that dependency's latency becomes yours and then your outage. A dependency that is failing, not just occasionally slow, needs the caller to stop trying for a while, which is the circuit breaker: open to fail fast and spare the struggling service, half-open to test recovery, closed when healthy. And a caller that cannot get an answer should degrade, returning what it knows, rather than hang or error.

**Quick checks**
- Recall: what are the circuit breaker's three states, and what does each do?
- Why: why is a timeout alone not enough, and what does the breaker add on top of it?
- Diagnose: your feed service goes down whenever a downstream service merely gets slow, even though the downstream never fully fails. What two mechanisms are missing, and what does each fix?

---

## Module 5b consolidation quiz (end of slice)

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. A synchronous call to a dependency inherits that dependency's ____ ; under load a hung dependency blocks every ____ waiting on it, turning one slow service into your ____ .
2. A down service refuses the connection ____ ; a slow or hung service is the dangerous one, which is why the fix targets the ____ case.
3. The first fix is a client-side ____ on the call (default `HYDRATE_TIMEOUT_SECONDS=2.0`), so a hung dependency costs a bounded wait instead of minutes.
4. The timeout alone is not enough because every request still pays the full ____ and you keep ____ a struggling service.
5. The circuit breaker's three states: ____ (calls flow, failures counted), ____ (stop calling, fail fast), ____ (one trial call after the reset window).
6. The breaker opens after ____ consecutive failures (default 5); it closes again when a ____ trial succeeds after `BREAKER_RESET_SECONDS` (default 10).
7. When the call fails or the breaker is open, feed-svc returns a ____ feed (ids with `degraded: true`), HTTP ____ , instead of a hang or a 500.
8. The breaker is ____ , one per feed-svc instance; a fleet-wide breaker or a service ____ is the production step.
9. Scenario: during a traffic spike, posts-core slows to several seconds per request but never fully crashes, and soon feed-svc stops serving feeds entirely. Explain the cascade, and describe exactly what a timeout plus a circuit breaker would each change about the outcome.
10. Scenario: posts-core was down for two minutes and is now healthy, but you did not touch feed-svc. Explain how feed-svc resumes serving fully hydrated feeds on its own, naming the state transition that makes the first successful call happen and what would have happened if that trial had failed.
