# Practical System Design: Build It, Break It, Scale It — Design Document

**Date:** 2026-12-07
**Status:** Approved 2026-12-07 — blueprint locked; Part 1 build planning begun
**Author:** Course creator (12+ yrs software engineering) with Claude

---

## 1. Intent & the Why

Experienced engineers accumulate *theory* — OOP, SOLID, load balancers, caches, queues — but have no place to *practice* it. The structural reason: most engineers join companies with mature, already-built systems (or off-the-shelf software), so they inherit architectural decisions instead of making them. They can name the components but freeze when asked to compose them into a working whole, and they've never felt a system break under load and had to fix it.

This course closes that gap. It is **not** an interview-prep course (though interview-readiness falls out of it for free). It gives the learner the one thing their job won't: a greenfield system they build from scratch and then **evolve under deliberate scaling pressure**, where each stage *breaks* something real, they diagnose the bottleneck, fix it, and name the tradeoff they just bought.

**The core pedagogical move (the whole differentiation):** make failure visible. Every stage loads the system until it visibly falls over — real p99 latency, error rates, saturated resources — *before* the fix is revealed. The learner diagnoses first, then fixes, then records the tradeoff and a "when you reach for this / when you don't" decision rule. We teach the *decision*, not the destination.

### Why now / market validation
Research across the current market (Dec 2026) confirms:
- The field is **saturated** with interview prep (Grokking/DesignGurus, Hello Interview, Educative) and concept-explainers (ByteByteGo, Alex Xu's books, most YouTube).
- It is **nearly empty** on "actually build and evolve a running system in code." The one close commercial analog (Ozkaya's Udemy microservices course) is diagram/pattern-driven and marches straight to microservices as the destination.
- The exact pain we target — *"I'm on a mature/off-the-shelf team and have nowhere to practice"* — is widely echoed and unsolved (e.g., a TeamBlind thread literally titled *"system design without working on systems"*).
- Learners explicitly wish for: **one example carried top-to-bottom**, **build-from-empty-canvas and scale it**, and **practice making tradeoffs** rather than reading someone else's answer key.

The battle-tested scaling narrative (Alex Xu's "0 to millions," AWS's "Scaling to 10M users," Donne Martin's system-design-primer benchmark→profile→fix loop) has always been delivered as a *slide deck*. Turning it into a **buildable, breakable, git-tagged repo** is the open opportunity.

---

## 2. Audience

- **Primary:** junior and mid-level engineers who have theory but no practical system-design reps.
- **Secondary:** senior engineers who want comparative judgment, modern (post-FAANG-era) problems, and a refresher with real breakage.
- Served in one course via **tiering** (see §6): mechanics for juniors, a judgment/"when-NOT-to" layer and optional deep-dives for seniors, around a shared evolving project.

---

## 3. Goals, Non-Goals, Anti-Goals

### Goals
- Learner ends able to **compose** components into a coherent system and **justify** each choice.
- Learner has felt systems break and fixed them — **practical evidence**, not just vocabulary.
- Learner leaves with a **portfolio-grade repo** they built and can show an employer.
- Interview-readiness as an explicit **byproduct** (short "present this stage in an interview" capsules).

### Non-Goals
- Not an interview-cram course; not a catalog of "design Twitter / design Uber" set-pieces.
- Not a tool tour (not "here are 50 AWS services / patterns").
- Not academic distributed-systems theory for its own sake.

### Anti-Goals (would make this a failure even if "complete")
- Becoming a **tool tour** — 300 lessons of patterns with no judgment (the Ozkaya failure mode).
- **Cargo-culting** — introducing Kafka/NoSQL/microservices before a problem demands them.
- **Microservices-as-destination** — implying decomposition is the goal rather than a context-dependent tradeoff. We must explicitly teach that a well-scaled modular monolith is often the right *permanent* answer.
- Theory that never connects to the running code (the "too abstract / too shallow" complaint).

---

## 4. Constraints

- Single creator producing A (repo) + B (video). Production budget is time; de-risk via **phased release** (§7).
- Must stay **one continuous codebase** — the single evolving repo is the core differentiator; avoid sprawl.
- Content must serve a mixed junior→senior room without drowning juniors or boring seniors.
- Primary language chosen for teaching clarity + reach (Python), with a later Go port.

---

## 5. Approaches Considered

We weighed three production shapes:

- **A — Code-first (git-tagged repo + written lessons + runnable load tests).** The repo *is* the product; lowest effort to ship; strongest differentiation; underpins everything else.
- **B — Video-led hybrid (A + recorded build/break/fix).** Market-standard format; best for the junior-heavy audience (worked-example video); higher production cost.
- **C — Cohort / live.** Highest price power and accountability; doesn't scale; needs an existing audience.

**Decision: A + B together constitute the course, plus an async community layer. C (live cohort) is parked.**

- A is built first (the repo is the backbone all tiers need), then B (video) is recorded on top of it.
- Instead of live sessions, a **lightweight async community** — creator's social handles + per-module discussion threads — provides the "collaborative / interaction along the course" the creator wants, without the recurring time cost of cohorts.
- Rationale: A is the hard differentiated core and de-risks B; video is the right wrapper for juniors but an expensive bet to make before the material is validated; cohort is a later move once there's an audience.

---

## 6. Decided How (the decisions we've made)

| Decision | Choice | Notes |
|---|---|---|
| **Reference project** | **Single social feed app** (working name "Echo") + a **limited-capacity "Drops" feature** | One evolving codebase that breaks differently at every stage; the Drops feature manufactures the clean oversell/race break without a second project. |
| **Primary language** | **Python (FastAPI)** | Most junior-friendly, reads like pseudocode, largest audience. |
| **Second language** | **Go port as fast-follow bonus** | Built after Python is validated; Go concurrency primitives become a teaching asset in the race-condition module. Not built in parallel. |
| **Length** | **Comprehensive (~25 hrs video)** | Justified by juniors-inclusive scope (full theory block) + the ~22-failure-mode catalog + senior deep-dives. |
| **Learner prerequisites** | **Working fluency, + we scaffold** | Assume learner can write a basic endpoint, read SQL, use a terminal. We ship a Docker setup guide + starter repo so tooling never derails them; 0.9 ("running app in 50 min") holds. |
| **Back-half depth** | **Code the service split; reason-then-implement the capstone** | Module 5 refactors Echo into real running services. Module 6: learner re-derives the design for a new requirement, *then we commit to one approach and implement it for real* (see Capstone). |
| **Capstone requirement** | **Real-time DMs (WebSockets + pub/sub), implemented** | Chosen because it runs on the laptop substrate, is bounded, and forces re-application of statelessness + pub/sub. Multi-region is covered as a reasoning-only "where you'd go next". |
| **Release** | **Build in module order; single complete public launch** | No public "Phase 1 only" release — Modules 0–3 are the commoditized slice ("scale to your first N users"), so launching them alone would debut with the one part the market already has. Instead: build A-first in module order (always a working product), run a **small private beta** of early modules for validation, launch publicly as one complete course once the differentiated back half is done. |
| **Timeline** | **No fixed deadline, quality-first** | Optional deep-dives and the Go port stay off the critical path. |
| **Format** | A (repo) + B (video) + async community | Per-module tiers: **Watch** / **Build-along** / **Capstone**. |
| **Pricing** | One-time **lifetime, ~$129–149** | Market norm is lifetime (resented subscriptions); comprehensive scope supports the upper end. Non-interview course sells on skill/confidence/portfolio, not comp uplift. |
| **Interview-readiness** | Byproduct capsules | Short "present this stage in a 45-min interview" segments, not the frame. |
| **Learner lab substrate** *(builder call)* | **Local Docker Compose** | The full distributed topology (multiple instances, LB, replicas, shards, services) runs as containers on the learner's laptop — no learner cloud spend; every break reproduces on modest hardware. A cloud path is optional/advanced. Each asserted break must be validated to reproduce reliably before its stage order is locked. |
| **Feedback model (no cohort)** *(builder call)* | **One-time content, not live grading** | Literal-tier tasks auto-check against tests; inference/judgment-tier tasks ship with solution branches + written model answers & rubrics (incl. "why these alternatives lose under this constraint") + seeded community discussion prompts. No recurring creator grading time. |

### The reference project — "Echo"
A small social content app: sign up / log in, post short text + an image, follow others, see a feed, like posts, get notifications. **v1 is tiny** (5–6 endpoints, one DB, single process) and must be fully built in the first project session. It deliberately contains the three ingredients that guarantee downstream breakage: **(1) auth/sessions, (2) user-uploaded media, (3) both a read-heavy path (feed) and an async-work path (notifications/fan-out).** A **"Drops"** feature (limited-capacity events/RSVPs, N seats) is added to produce the fixed-inventory-under-contention (oversell) race.

### The recurring ritual (every stage)
1. **Load-test / observe** → watch it fall over, show real numbers (p99, error rate, saturated resource).
2. **Diagnose** the bottleneck *before* the fix is revealed.
3. **Fix** — introduce exactly one new concept.
4. **Name the tradeoff** — what you gained, what you paid, the new failure mode.
5. **Decision rule** — "reach for this when ___; do NOT when ___."

### Tiering (serving juniors + seniors)
- **Whole-class anchor open/close** each module; tiered middle.
- Three task tiers per stage: *literal* (implement as directed), *inference* (diagnose which bottleneck), *judgment* (defend vs. two alternatives under a changed constraint).
- **Two altitudes** on every topic: the **mechanic** (junior) and the **decision rule + new failure mode + "when NOT to"** (senior).
- **Optional, stigma-free deep-dives** attached to stages (e.g., consistent-hashing math, Raft, CRDTs, WebSockets).
- **Tradeoff ledger / decision journal** maintained across the whole course.

---

## 7. Curriculum — Module → Topic → Video Duration

Target total: **~25 hrs** of core video (deep-dives optional/additional). Durations are planning estimates for the *video* (B); each topic also has a repo stage/exercise (A). The arc deliberately surfaces a catalog of **~22 named failure modes** (see §7.1); every one is either staged as a reproducible break or flagged as an optional deep-dive.

> **Build order (A-first):** Modules 0→6 in sequence, so there is always a working product. **Validation:** small private beta of the early modules during the build. **Public launch:** one complete course once the differentiated back half (Modules 4–6) is done — no public "Modules 0–3 only" release.

### Module 0 — Foundations (~4.5 hrs) · *the theory, up front*
Just enough to reason clearly, not a computer-science course. We lay the groundwork before writing any scaling code.
| # | Topic | Duration |
|---|---|---|
| 0.1 | Follow one request from the browser to the database, and see where the time goes | 25 min |
| 0.2 | What we mean by fast, and how we measure it (latency, throughput, percentiles) | 20 min |
| 0.3 | Databases, part 1: tables, indexes, and why a query gets slow | 35 min |
| 0.4 | Databases, part 2: transactions and isolation levels | 30 min |
| 0.5 | Databases, part 3: a first look at replication and partitioning | 25 min |
| 0.6 | Sizing the system on the back of an envelope | 30 min |
| 0.7 | Making sense of consistency and CAP | 25 min |
| 0.8 | How we will work: measure, find the bottleneck, fix it, repeat | 20 min |
| 0.9 | Meet Echo, and get the first version running | 50 min |

### Module 1 — Monolith baseline (~2 hrs)
| # | Topic | Duration |
|---|---|---|
| 1.1 | Why starting with a single app is the right call | 15 min |
| 1.2 | Keeping the code tidy inside one app | 30 min |
| 1.3 | Designing Echo's tables, and adding indexes that earn their keep | 35 min |
| 1.4 | Adding Drops, our limited-capacity feature | 20 min |
| 1.5 | Our first load test, and watching the server run out of room | 20 min |

### Module 2 — Vertical scaling (~1.5 hrs)
| # | Topic | Duration |
|---|---|---|
| 2.1 | Give it a bigger machine, and move the database onto its own | 30 min |
| 2.2 | Where a bigger machine stops paying off | 20 min |
| 2.3 | One machine is still one machine: the ceiling and the single point of failure | 25 min |
| 2.4 | When vertical scaling helps, and when it is just buying time | 15 min |

### Module 3 — Horizontal scaling (~3 hrs) · *the first big break*
| # | Topic | Duration |
|---|---|---|
| 3.1 | Running several copies of Echo behind a load balancer | 25 min |
| 3.2 | The break: logged out at random, and images that go missing | 25 min |
| 3.3 | Making Echo stateless, and deciding where sessions should live | 35 min |
| 3.4 | Storing uploads somewhere every server can reach | 30 min |
| 3.5 | How the load balancer decides, and why sticky sessions bite you | 30 min |
| 3.6 | The new weak spots we just created, and adding redundancy | 25 min |

### Module 4 — Scaling the data tier (~9 hrs) · *the core of the course*
Each row below also names the failure mode it teaches (see the coverage map, §7.1).
| # | Topic | Duration | Failure mode |
|---|---|---|---|
| 4a.1 | Adding read replicas to take the read load | 30 min | — |
| 4a.2 | When your own post is not there yet: reading from a replica | 30 min | replication lag, stale reads |
| 4a.3 | When one slow query freezes the whole app | 25 min | connection pool exhaustion |
| 4b.1 | Caching, starting with cache-aside | 30 min | — |
| 4b.2 | Other ways to cache, and when each one fits | 25 min | — |
| 4b.3 | When a popular key expires and everyone hits the database at once | 35 min | cache stampede, inconsistency |
| 4b.4 | The celebrity problem: one key everybody wants | 30 min | hot keys |
| 4b.5 | Two more cache failures: requests for missing keys, and everything expiring at once | 25 min | cache penetration, avalanche |
| 4c.1 | Moving work off the request with queues, and building the feed | 40 min | — |
| 4c.2 | Making message handling safe to retry | 35 min | duplicate execution, ordering |
| 4c.3 | When the queue backs up, or one bad message blocks the rest | 30 min | head-of-line blocking, poison pills |
| 4c.4 | Keeping the database and the queue from drifting apart | 30 min | dual-write (outbox) |
| 4d.1 | Two people, one last seat: racing for the same data | 35 min | lost updates, double-booking, TOCTOU |
| 4d.2 | Ways to stop the race: locks, transactions, and unique keys | 40 min | — |
| 4d.3 | Deadlocks: when two transactions wait on each other forever | 25 min | deadlocks, livelocks |
| 4d.4 | Locking across servers, and the late write that clobbers good data | 25 min | zombie writes, fencing tokens |
| 4e.1 | Splitting the data across machines, and picking a good shard key | 30 min | — |
| 4e.2 | When one shard runs hot, and the pain of moving data around later | 35 min | data skew, resharding |

### Module 5 — Microservices (~3.5 hrs)
| # | Topic | Duration |
|---|---|---|
| 5.1 | Splitting Echo into separate services | 35 min |
| 5.2 | Life without a single database transaction (sagas, and the outbox again) | 35 min |
| 5.3 | Stopping one slow service from dragging down the rest | 40 min |
| 5.4 | The plumbing services need: finding each other, a gateway, and tracing | 35 min |
| 5.5 | Should you actually do this? The honest case for and against, argued on Echo | 40 min |

### Module 6 — Capstone and interview prep (~2.5 hrs)
| # | Topic | Duration |
|---|---|---|
| 6.1a | A new feature lands: real-time direct messages. How would you design it? | 35 min |
| 6.1b | Pick one design and build it for real: direct messages over WebSockets | 45 min |
| 6.1c | Going global: what a second region would take (walked through, not built) | 20 min |
| 6.2 | Turning what you built into strong interview answers | 40 min |
| 6.3 | Your decision journal: every tradeoff in one place | 25 min |

### Optional deep-dives (additional, self-selected — senior track)
These include the three failure modes that are hard to stage honestly on a laptop, so they are taught as reasoning/deep-dive rather than faked as live breaks:
- **Split-brain, leader election & consensus (Raft)** — network partition → two primaries → conflicting writes (reasoning on top of 4a replication).
- **Clock drift, out-of-order events, Last-Write-Wins & logical clocks** (CRDTs / vector clocks) — why wall-clock ordering corrupts state (builds on 4c.2 ordering).
- **Storage engines: B-tree vs LSM — write amplification & compaction spikes** — why Cassandra/RocksDB latency jumps under background compaction (relevant only if a learner swaps in an LSM store; we run Postgres).

Plus: consistent-hashing math (at 4e) · WebSockets & pub/sub internals (foreshadows the capstone) · the **Go port** walkthrough (concurrency at 4d).

### 7.1 Failure-mode coverage map
The curriculum is designed against a catalog of ~22 named failure modes. **Staged as reproducible breaks:** lost updates/dirty writes, double-booking, TOCTOU, deadlocks & livelocks, replication lag/stale reads, dual-write/outbox, cache stampede, cache penetration, cache avalanche, cache inconsistency, duplicate execution/idempotency, retry storms & cascading failure, hot keys/partitions, head-of-line blocking/poison pills, zombie writes/fencing tokens, connection-pool exhaustion, data skew/resharding. **Covered as optional deep-dives (reasoning, not live breaks):** split-brain/consensus, clock drift/out-of-order/LWW, write amplification/compaction.

### 7.2 Assessment & quizzes
Retrieval practice, shaped so it reinforces judgment rather than rewarding trivia. All of it fits the no-cohort feedback model (§6): multiple-choice is auto-checked; open-ended questions ship with a model answer.
- **After each topic — 3 quick checks** (not 5): one recall, one "why / tradeoff", and one diagnose-or-decide question (e.g. "the error rate spiked after we added replicas — what's the likely cause?"). The diagnose question is the one that matters most here.
- **After each module — a ~10-question consolidation quiz**, mostly auto-graded, ending with 1–2 scenario questions ("here is a system and a symptom — what's happening, and what would you change?") graded against a model answer. Feeds the tradeoff ledger.
- The "pause and predict before the fix" moments already act as mini-quizzes; the formal ones reinforce them.
- *Adjustable:* the creator may opt for a full 5 questions per topic; if so, at least two should be scenario-based rather than recall.

---

## 8. Cross-cutting thread: Observability & the Course Toolkit

Observability is introduced in Module 0 (what to measure) and used in *every* load-test moment thereafter — the learner always sees the metric that proves the break and the metric that proves the fix. This is what makes "failure visible" real rather than asserted.

### The toolkit
All free, open-source, runs in Docker, no accounts, no learner cloud spend. Pre-wired in the starter repo and revealed progressively (learners *read* the dashboards, they don't assemble the toolchain).

| Need | Tool | Role |
|---|---|---|
| Load generation | **Locust** *(decided)* | Python load scenarios (same language as the app) + its own live web UI showing RPS / response times / failures. Produces the traffic that triggers each break. |
| Fault injection | **Toxiproxy** + `docker compose stop`/`scale` | Inject latency, timeouts, dropped connections on any dependency (service, DB, cache); kill a service outright. Powers "break service B while A is calling it." |
| Metrics + dashboards | **Prometheus + Grafana** | Live RPS, p50/p95/p99, error rate. The "mission control" pane watched during every break. App instrumented via OpenTelemetry / `prometheus-client`. |
| Logs | **Loki + Promtail** | Log aggregation in the same Grafana pane — latency spike and error-log flood seen side by side. |
| Distributed tracing (Module 5+) | **OpenTelemetry + Jaeger** | See a single request hop across services and *where* it fails; makes cascading failure visible. |

### Progressive reveal (so juniors aren't drowned)
- **Module 0:** Locust + a basic Prometheus/Grafana dashboard.
- **Module 4:** Loki logs; Toxiproxy for dependency faults (latency/timeouts on replicas, cache, queue).
- **Module 5:** OpenTelemetry + Jaeger tracing across services.

**Load generator: Locust** (decided) — chosen for language consistency with the Python course and its built-in live UI.

---

## 9. Sample Script (style reference) — Topic 3.2, "The break"

> **[On camera / screen: two app instances running behind a load balancer, terminal + dashboard visible]**
>
> "Okay — remember what we just did. We were pinned on one box, so we put a load balancer in front and spun up a *second* instance of Echo. More boxes, more capacity. Problem solved, right?
>
> Let me log in as our user, Mia. [logs in] I'm in, I can see my feed. Now watch the dashboard — the load balancer is round-robining requests. I'll just refresh a few times… [refreshes] …and — there. I'm logged out. I didn't log out. I didn't do anything. Why am I logged out?
>
> [pulls up both server logs side by side] Here's why. When Mia logged in, instance A created a session and stored it *in its own memory*. The next request went to instance B — round-robin, remember — and instance B has never heard of Mia. No session. So: logged out.
>
> And it's worse. Let me post a photo. [uploads] Looks fine. Now refresh… broken image. 404. Because the upload landed on instance A's local disk, and this request is being served by B, which doesn't have the file.
>
> So here's the thing I want you to sit with before I show you the fix. *We didn't break the app by adding a server. We exposed an assumption the app was always making* — that there's only one of it. State living inside the process was fine with one box. The moment there are two, every piece of in-process state is a bug.
>
> [pause] Pause the video. Given what you just saw, write down: where is Echo keeping state right now, and which of those will break under more than one instance? Then come back and we'll fix them one at a time — and I'll show you what each fix *costs*."
>
> **[Senior layer / lower-third callout]:** *"Sticky sessions would 'fix' the login bug in 30 seconds. We're not going to — and in the next clip I'll show you exactly what sticky sessions cost you the day an instance dies."*

Full scripts for each topic are produced module-by-module during build (A→B production), not all upfront.

---

## 10. What's left to the builder
- Exact DB/cache/queue/object-store technologies (e.g., Postgres, Redis, a queue, S3-compatible store) — chosen during build to match Echo; principles stay technology-agnostic in narration.
- Load-testing tooling and the specific traffic profiles per stage.
- The *creator's recording* substrate (the learner's is decided: local Docker Compose, §6).
- Visual/branding, platform to host the course, and exact per-topic script wording.
- Final naming ("Echo", "Drops", course title).

---

## 11. Resolved in review (builder-check pass)
All load-bearing gaps from the builder-check are now closed and recorded in §6:
- **Learner lab substrate** → local Docker Compose (builder call).
- **Feedback without a cohort** → one-time content: tests + solution branches + model answers/rubrics + seeded prompts (builder call).
- **Back-half depth** → code the service split; reason-then-implement the capstone (creator decision).
- **Capstone requirement** → real-time DMs via WebSockets + pub/sub, implemented; multi-region reasoning-only (creator decision).
- **Junior prerequisites** → working fluency + we scaffold (creator decision).
- **Packaging/release** → single complete public launch, build A-first in module order, private beta for validation (creator decision).
- **Timeline** → no fixed deadline, quality-first (creator decision).

No open questions remain for approval.
