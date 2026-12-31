# Module 5c: Finding each other, a gateway, and tracing (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are grounded in the real stage-05c Echo repo.

This is the third slice of Module 5, topic 5.4. The split now has a Feed service (5a) protected by a circuit breaker (5b). This slice adds the plumbing that any multi-service system needs: a single front door, a way for services to find each other, and a way to follow one request as it crosses them. Record from the stage-05c code:

```
git checkout stage-05c-plumbing
uv sync
docker compose up -d db
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  build posts-core feed-svc feed-worker gateway posts-core-relay
docker compose -f docker-compose.yml -f docker-compose.microservices.yml \
  up -d db redis posts-core posts-core-relay feed-svc feed-worker gateway
```

posts-core now runs a tracing wrapper (`services.posts_core.app:create_posts_core_app`), so `src/echo` stays untouched. The captured run is in `docs/stages/stage-05c-findings.md`, the reasoning in `docs/stages/stage-05c-plumbing.md`. Signup/login curls need `-H "Content-Type: application/json"`.

Slice target: about 35 minutes, one topic.

---

## 5.4 Finding each other, a gateway, and tracing (35 min)

**Goal:** the learner can explain why a split needs a single entrypoint, what service discovery is and its spectrum, and how a propagated trace id makes a cross-service request debuggable.

**Cold open:** "You have three services now. A client should not have to know three URLs, and when a feed request misbehaves you should be able to follow that one request across all three services. A monolith gave you both for free: one address, one log file. Split it up and you have to build them back. That plumbing is this lesson."

**Outline**
- One entrypoint, the gateway: a client talks to one address; the gateway routes `/feed` to feed-svc and everything else to posts-core, and it is the only service exposed. It is also where cross-cutting concerns live, auth (from 5a) and now tracing. Internal services are not reachable from outside at all.
- Service discovery: how does the gateway know where feed-svc and posts-core are? It resolves a service name to a URL. Echo's registry is the smallest thing that counts: a dict built from two environment variables, with one `resolve(name)` function as the single place code asks "where is X" and a clear error for an unknown name. In this stage the gateway routes through it; feed-svc has a single upstream and still reads it from its own config, so only the gateway is wired through the registry so far.
- The discovery spectrum, named: a hardcoded env registry (what we built, read once, assumes whatever it returns is reachable), DNS-based discovery (a name resolves to whichever replicas are currently up), a dedicated registry like Consul or etcd or a service mesh (health-aware, dynamic). The difference that matters: a real system knows when an instance died and routes elsewhere; ours does not.
- Tracing, the heart of this slice: a request that crosses three services is nearly impossible to debug if each service logs its own disconnected id, because you cannot tell which lines belong to the same request. The fix is one trace id, minted at the first service to see the request (the gateway) if the client did not supply one, reused if they did, forwarded on every outbound call, and logged at every hop. Then you grep one id and see the whole path.
- Trace versus span, briefly: one trace id identifies the whole request across services; each hop gets a fresh span id under that trace, so you can also see the per-hop structure. Echo carries the trace id in a W3C `traceparent` header, the same standard real tracers use.
- The honest limit: this is a hand-rolled single-header trace with grep-per-service, not OpenTelemetry with spans, context propagation, sampling, a collector, and a Jaeger or Tempo UI. Those are the production step. There is no central log aggregation here, so grepping each service stands in for what a tracing backend would show you as one waterfall.

**On screen / demo steps**
1. Show the three pieces: `services/gateway/app.py` (one entrypoint, routes via `discovery.resolve`, installs `TraceMiddleware`, forwards the trace id), `services/discovery.py` (the `resolve` registry), and `services/tracing.py` (`TraceMiddleware` mints-or-reuses + logs, `propagation_header` forwards, `configure_logging` sends the lines to stdout). Note posts-core gets tracing via the `services/posts_core/app.py` wrapper, leaving `src/echo` untouched.
2. Part 1, one request one id: warm a feed through the gateway, then `GET /feed` and grep the logs for its trace id:
   - `docker compose ... logs gateway feed-svc posts-core | grep trace_id=<id>` shows the SAME id in all three services, in hop order (gateway, then feed-svc, then posts-core), a few milliseconds apart, across `GET /feed` at the edge and `POST /internal/posts:batch` at posts-core. One request, followable end to end.
3. Part 2, a second request gets a different id: repeat `GET /feed`, grep its id, show it is shared across the three services and distinct from the first request's. Each no-traceparent request mints a fresh id.
4. Part 3, a client-supplied id is reused: `curl -H "traceparent: 00-<32hex>-<16hex>-01" .../feed`, grep that exact id, show all three services logged it rather than minting a new one. This is how a caller with its own tracer stitches Echo's hops into its trace.
5. Name the logging gap honestly if you want the real lesson: under a bare uvicorn the middleware's INFO lines did not reach stdout until `configure_logging()` attached a stdout handler, so the grep worked only after that was wired. Back the demo with `uv run pytest tests/services/test_tracing_propagation.py tests/services/test_tracing_logging.py -q`.

**Takeaway:** a split needs a single entrypoint (the gateway), a way for services to find each other (discovery, from a hardcoded env registry up to a health-aware system like DNS or Consul), and a trace id that is minted once, reused if the client supplied one, forwarded on every hop, and logged everywhere, so one cross-service request is attributable by grepping one id. All three are things a monolith gave you for free and a split makes you rebuild.

**Quick checks**
- Recall: what three pieces of plumbing does this slice add, and which one is the single public entrypoint?
- Why: why is a single shared trace id necessary to debug a request that crosses three services?
- Diagnose: a feed request is returning wrong data and you have three services' logs. What one thing lets you isolate just the lines belonging to that one request, and where does that value come from?

---

## Module 5c consolidation quiz (end of slice)

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. The ____ is the single public entrypoint; it routes `/feed` to feed-svc and everything else to ____ , and internal services are not reachable from outside.
2. Service ____ answers "where is service X"; Echo's registry is a dict built from ____ variables with one `resolve(name)` function and an error for an unknown name.
3. The discovery spectrum: a hardcoded env registry (read once, not health-aware), ____ -based discovery (a name resolves to live replicas), and a dedicated registry like ____ or etcd or a service mesh.
4. A request crossing three services is hard to debug because each service logs a ____ id; the fix is ____ trace id shared across the request.
5. The trace id is minted at the ____ service to see the request (if the client sent none), ____ if the client supplied one, forwarded on every outbound call, and ____ at every hop.
6. One ____ id identifies the whole request; each hop gets a fresh ____ id under it. Echo carries it in a W3C ____ header.
7. Under a bare uvicorn the middleware's INFO lines did not reach stdout until ____ attached a stdout handler, which is why the grep worked only after that fix.
8. The production version uses ____ (spans, context propagation, sampling, a collector, a UI) instead of hand-rolled grep-per-service.
9. Scenario: a client reports that one specific feed load returned stale data. You have gateway, feed-svc, and posts-core logs. Walk through exactly how you would isolate the log lines for that one request, and say what the client could include in its request to make this even easier.
10. Scenario: your env registry points the gateway at `feed-svc:8000`, but feed-svc has three replicas and one is wedged. Explain why this registry cannot route around the bad replica, and name the kind of discovery system that could.
