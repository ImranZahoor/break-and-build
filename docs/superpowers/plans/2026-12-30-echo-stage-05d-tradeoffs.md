# Echo Stage 05d (Should you actually do this?) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close Module 5 with the honest verdict: run the monolith and the split side by side, measure what the split actually cost versus what it bought, and write the case for and against plus a decision rubric, argued on Echo's own numbers.

**Architecture:** This is a measurement-and-writing stage, not a code-feature stage. A throwaway comparison harness (documented in the findings, not committed product code, same precedent as stage-04d's `claim_race.py` and stage-05a's `dual_write_break.py`) drives the same feed-read workload against both topologies and captures real latency and operational-surface numbers. Those feed a findings doc and a lesson doc that argue the course's anti-cargo-cult thesis: a well-scaled modular monolith is often the right permanent answer, and this one split was worth building only because the fan-out genuinely benefits from independent scaling.

**Tech Stack:** Docker Compose (both the base monolith and the `microservices` profile), curl/python for timing, the existing test suite. No new dependencies, no new committed product code expected.

**Spec:** `docs/superpowers/specs/2026-12-30-echo-module-05-microservices-design.md` (Module 5, topic 5.5)

## Global Constraints

- Build on stage-05c (branch `build/module-05`, stacked). This is the final Module 5 sub-stage.
- No new committed product code and NO change to `src/echo` or any `services/*` product file: the comparison harness is a throwaway shown in the findings (like prior stages' demo scripts), not committed. If any measurement genuinely needs a tiny committed helper, it is the only exception and must be justified; default is zero product code.
- The monolith (`docker compose up`) and the split (`microservices` profile) both already exist and work; this stage runs them, it does not change them. All 167 existing tests stay green, unmodified.
- The verdict must be honest and match the course anti-goals: do NOT conclude "microservices are better"; the expected conclusion is that the split cost real latency and operational surface and was justified only for the one piece (the feed fan-out) that needed independent scaling, with the modular monolith the right default. If the measured numbers somehow contradict that, report them honestly and reason from them rather than forcing the thesis.
- Numbers are illustrative-from-one-run (same convention as every prior findings doc), the mechanism/argument is the reproducible part.
- COMMIT STYLE + DOC PROSE: short lowercase subjects; NO Co-Authored-By; NO Claude attribution; no em-dashes/en-dashes/scare quotes/fluff.
- Ends on tag `stage-05d-tradeoffs` (controller creates after final review).

## Review Focus

- **The comparison is apples-to-apples:** the same operation (a hydrated feed read for a warmed-up user) measured on both topologies, so the latency delta is the split's overhead, not a different workload. Pinned in Task 1.
- **The extra-hop cost is shown, not asserted:** the split's feed read is measurably slower than the monolith's by roughly the inter-service hop (the gateway proxy + the feed-svc to posts-core hydrate call), with real numbers. Pinned in Task 1.
- **The operational surface is counted concretely:** monolith (one app process, one database) versus split (gateway + posts-core + feed-svc + relay + feed-worker + redis + db), named as the real cost. Pinned in Task 1.
- **The verdict is falsifiable and honest:** the lesson states when to split and when not to, as a rubric a reader can apply, and does not overclaim. Pinned in Task 2.
- **Module 5 is marked complete correctly:** README and course index reflect all four sub-stages (05a-05d) with the right tags. Pinned in Task 2.

---

## Task 1: measure both topologies and write the findings

**Files:**
- Create: `docs/stages/stage-05d-findings.md`
- (No committed code; the harness is a throwaway script reproduced in the findings.)

**Interfaces:**
- Consumes: the base monolith (`docker compose up -d`, `GET /feed` on the app's own port, authenticated) and the split (`microservices` profile, `GET /feed` through the gateway on 8100), both already built in 05a-05c.
- Produces: `docs/stages/stage-05d-findings.md` with the captured comparison.

- [ ] **Step 1: Warm an identical scenario on both topologies.** On the monolith: bring up `docker compose up -d` (app + db + redis as needed; enable the fanout path the monolith supports so the feed is populated the same way), sign up a follower and an author, follow, post, let the feed populate, confirm `GET /feed` returns the hydrated post. On the split: the `microservices` profile, same signup/follow/post through the gateway, same hydrated `GET /feed`. Use the `-H "Content-Type: application/json"` note from prior findings.
- [ ] **Step 2: Measure feed-read latency on each.** Time a warmed `GET /feed` many times (e.g. 50-100 sequential requests) on the monolith and on the split-through-the-gateway, and capture a simple summary (median and a high percentile, or min/mean/max) for each. A short throwaway python/curl loop is fine; show it in the findings. The point is the DELTA: the split's feed read pays the gateway proxy hop plus feed-svc's hydrate call back to posts-core, which the monolith does in-process.
- [ ] **Step 3: Count the operational surface of each.** Monolith: list the processes and stores actually needed for a working feed (app, db, and redis if fanout is on). Split: list every service in the `microservices` profile (gateway, posts-core, posts-core-relay, feed-svc, feed-worker, redis, db) and note what each adds (a new deployable, a new failure point, more to monitor/trace, which is why 05b/05c existed at all).
- [ ] **Step 4: Write `docs/stages/stage-05d-findings.md`** in the stage-05c-findings shape: `## Setup` (bring up both topologies), numbered `## Part N` (Part 1 the same feed works on both; Part 2 the latency comparison with real numbers and the throwaway timing script; Part 3 the operational-surface count), `## Reading these together` table (latency delta; process/store counts; failure modes added), `## Reproducing this` ending in teardown of both. Mark numbers illustrative. If a topology cannot be brought up live in this environment, capture what you can and label clearly what was measured versus reasoned; do NOT fabricate timings.
- [ ] **Step 5: Run the full suite** `uv run pytest -q` (confirm still 167, unaffected), then **Commit** -- `git commit -m "stage-05d measure monolith versus split"`

---

## Task 2: write the verdict lesson and mark Module 5 complete

**Files:**
- Create: `docs/stages/stage-05d-tradeoffs.md`
- Modify: `README.md` (stage-05d paragraph, move the `(current)` marker to 05d or to a "Module 5 complete" note), `docs/course/README.md` (add the 05d row; mark Module 5 done)

**Interfaces:**
- Consumes: the findings from Task 1 (cite its measured numbers).

- [ ] **Step 1: Write `docs/stages/stage-05d-tradeoffs.md`** (lesson, stage-05c shape): the honest case FOR the split (independent scaling/deploy/failure of the fan-out, the one piece whose load profile differs from the rest; team/ownership boundaries at larger scale), the case AGAINST (every cross-service call is a new latency cost and failure mode that needed a timeout, a breaker, and tracing just to stay debuggable; more deployables, more stores, more operational surface; a distributed transaction became an eventual-consistency saga); then the synthesis the whole course argues: a well-scaled modular monolith (stages 01-04e) is often the right PERMANENT answer, and you split out only the specific piece whose scaling/ownership needs diverge, not the whole app. End with `## Decision rules` -- a rubric: split when a component's scaling or deploy cadence or team ownership genuinely diverges and the monolith has been pushed first; do NOT split for tidiness, resume-driven design, or before a real problem (name the anti-goals: cargo-culting, microservices-as-destination). `## Known limits` -- Echo's split is one service for teaching; real orgs weigh org structure (Conway's law), independent deploy pipelines, and polyglot needs that Echo does not exercise.
- [ ] **Step 2: Update `README.md`** -- add the stage-05d paragraph in the stage-05c shape; move the `(current)` marker off 05c (either to 05d, or replace it with a note that Module 5 is complete). Match prose rules.
- [ ] **Step 3: Update `docs/course/README.md`** -- add the 05d row (tag `stage-05d-tradeoffs`, lesson/findings links) and reflect that Module 5 is now complete (all of 05a-05d present).
- [ ] **Step 4: Full suite** `uv run pytest -q` (still 167, docs-only), then **Commit** -- `git commit -m "stage-05d tradeoffs verdict and module 5 wrap"`

---

## Self-review notes

- **Spec coverage:** 5.5 (should you actually do this) = Task 1 (measure both topologies: latency delta + operational surface) + Task 2 (the for/against verdict + decision rubric + Module 5 completion). The "small comparison harness" is the throwaway in Task 1's findings; the "decision rubric" is Task 2's `## Decision rules`.
- **Type consistency:** no code interfaces; the two docs and the README/course-index updates are the deliverables, named consistently (`stage-05d-findings.md`, `stage-05d-tradeoffs.md`, tag `stage-05d-tradeoffs`).
- **Review Focus coverage:** apples-to-apples + extra-hop-shown + operational-surface-counted (Task 1), honest falsifiable verdict + Module 5 marked complete (Task 2). All pinned.
- **Proportion:** this is deliberately a short, docs-and-measurement stage with no committed product code; the plan is lean because the deliverable is two docs backed by one real measurement run.
- **Honesty guard:** the plan explicitly forbids forcing the thesis if the numbers contradict it, and forbids fabricating timings, consistent with every prior findings doc.
