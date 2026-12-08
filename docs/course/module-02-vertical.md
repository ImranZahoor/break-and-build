# Module 2: Vertical scaling (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are grounded in the real stage-02 Echo repo.

Record this module from the stage-02 code:

```
git checkout stage-02-vertical
uv sync
docker compose up -d
```

This module is deliberately short, and that is the point. Vertical scaling is the cheapest thing to try and the first thing that runs out. We tune the one thing stage 01 ran out of, give the box more room, measure how far that gets us, and find the new wall.

Module target: about 1.5 hours across 4 topics.

---

## 2.1 Give it a bigger machine, and move the database onto its own (30 min)

**Goal:** the learner can apply the cheapest scaling move: more resources and a tuned connection pool.

**Cold open:** "Stage 01 fell over because the connection pool filled up. The cheapest fix in the world is to make the pool bigger and the machine bigger. Let us do exactly that and see how far it goes."

**Outline**
- Vertical scaling means give the same process more: more CPU, more memory, a bigger database, more connections. No new moving parts.
- The direct fix for stage 01's wall: the connection pool was five plus ten. We make it tunable and turn it up. Echo already runs the database as its own service, so that separation is done.
- Why this is the right first move: it is a config change, not an architecture change. You should always try the cheap lever before the expensive one.
- What to turn up together: the app's pool size, the box's CPU and memory, and Postgres's own connection limit so a bigger pool actually has connections to hand out.

**On screen / demo steps**
1. Show the tunable pool: `src/echo/config.py` (the `db_pool_size`, `db_max_overflow`, `db_pool_timeout` settings) and `src/echo/db.py` (`build_engine` threading them into the engine). Contrast with stage 01's hard-coded default.
2. Show the box knobs in `docker-compose.yml`: `APP_CPUS`, `APP_MEMORY`, `DB_CPUS`, `DB_MEMORY`, and the raised Postgres `DB_MAX_CONNECTIONS`.
3. Bring it up tuned and run the same load test. Example tuned settings: pool 40 plus 20, app on more CPU and memory:
   ```
   DB_POOL_SIZE=40 DB_MAX_OVERFLOW=20 APP_CPUS=4 APP_MEMORY=2g docker compose up -d
   docker compose exec locust locust -f /mnt/locust/locustfile.py \
     --host http://app:8000 --headless -u 1000 -r 200 -t 90s
   ```
4. Watch Grafana and note the headroom: far more requests served, the error rate down, p99 down.

**Takeaway:** vertical scaling is a config change, not an architecture change. Always try the cheap lever first, and turn the pool, the box, and the database's connection limit up together.

**Quick checks**
- Recall: name three things you turn up when you scale vertically.
- Why: why raise Postgres `max_connections` when you raise the app's pool size?
- Diagnose: you raised the pool but not Postgres's limit. What happens to the extra connections?

---

## 2.2 Where a bigger machine stops paying off (20 min)

**Goal:** the learner can recognize diminishing returns and read the cost curve of vertical scaling.

**Cold open:** "Bigger is better, right up until it is not. Let me show you the numbers where doubling the machine stops doubling the result."

**Outline**
- Vertical scaling has a cost curve: the first upgrades are cheap and buy a lot, the later ones cost a lot and buy a little. Price per unit of capacity climbs.
- Show the real before and after from stage 02. Tuning took throughput from the hundreds-of-failed state to tens of thousands of requests, errors from the twenties of percent down to single digits, and p99 from the tens of seconds down to under a minute. A big win.
- But the same error came back at a bigger number: the connection pool still filled, just later. We did not remove the wall, we moved it.
- The honest framing: vertical scaling buys time. It is real headroom, but it is a stopgap with a number attached, not a solution.

**On screen / demo steps**
1. Open `docs/stages/stage-02-findings.md` and show the before and after side by side: baseline (pool 5 plus 10, small box) versus tuned (pool 40 plus 20, bigger box).
2. Point at the headline numbers: throughput up roughly an order of magnitude, errors down, p99 down, all labeled illustrative because they are from a laptop.
3. Point at the catch in the same doc: the same QueuePool error reappears at the higher load. The wall moved, it did not vanish.

**Takeaway:** vertical scaling has diminishing returns. It buys real headroom, but it is a stopgap with a number on it, and the wall moves rather than disappearing.

**Quick checks**
- Recall: what happens to the price per unit of capacity as you scale vertically?
- Why: why did the same connection-pool error come back after tuning?
- Diagnose: each machine upgrade is costing more and buying less. What is that telling you to do next?

---

## 2.3 One machine is still one machine: the ceiling and the single point of failure (25 min)

**Goal:** the learner can name the two hard limits of vertical scaling: a ceiling and a single point of failure.

**Cold open:** "Here is the part the benchmark does not put on a slide. Even tuned to the hilt, one machine has two problems you cannot buy your way out of."

**Outline**
- The ceiling: there is a biggest machine you can rent, and a single process can only use so much of it. You run out of room eventually, no matter the budget.
- The surprise from stage 02: the new wall was not the database we enlarged. It was the app process pinning its CPU, while the database sat almost idle. We spent money on the wrong thing, which is exactly why you measure.
- The single point of failure: it is still one process on one machine. If it crashes, if you deploy, if the box dies, everything is down. No amount of vertical scaling fixes that, because there is still only one of it.
- This is the honest end of the vertical road. The next move is not a bigger one, it is more than one.

**On screen / demo steps**
1. During a tuned load test, show `docker stats` with the app container pinned near its CPU limit while the `db` container sits low. This is the measured proof that the database was not the bottleneck.
2. Open `docs/stages/stage-02-vertical.md` to the section on the single point of failure and the ceiling, and read the decision rules.
3. Make the failure concrete: stop the single app container during a request loop and show that everything is down. One process, one point of failure.

**Takeaway:** one machine has a hard ceiling and is a single point of failure. In stage 02 the new wall was the app's CPU, not the database we enlarged, which is why you always measure before spending.

**Quick checks**
- Recall: what are the two hard limits of vertical scaling?
- Why: why did enlarging the database not help the second wall?
- Diagnose: your app is pinned on CPU and the database is idle. Name the next architectural move and why.

---

## 2.4 When vertical scaling helps, and when it is just buying time (15 min)

**Goal:** the learner has a clear decision rule for reaching for vertical scaling.

**Cold open:** "So is vertical scaling good or bad? Neither. It is a tool with a right time. Here is the rule."

**Outline**
- When it helps: it is the cheapest, fastest lever. When you need headroom now and you have not yet made the app able to run as more than one copy, turn the machine up. It buys you time to do the real work.
- When it is just buying time: when you are already paying a lot for a little, or when the thing you cannot survive is the single point of failure, more machine does not help. You need more machines, which means the app has to become stateless first.
- The rule: scale vertically first because it is cheap, and treat the headroom it buys as time to make the app horizontally scalable, not as a destination.
- Hand off to Module 3: the only way past the ceiling and the single point of failure is to run several copies, and that is exactly where the assumptions we left in stage 01 break.

**On screen / demo steps**
1. Slide: the decision rule in two lines. Reach for vertical when you need headroom fast and the app is not yet stateless. Stop leaning on it when the cost per unit climbs or the single point of failure is the risk.
2. Show the tradeoff-ledger entry for stage 02: gained a lot of headroom cheaply, still paid with a single point of failure and a hard ceiling, and would not rely on it as the final answer.
3. Point forward to Module 3: more than one copy, behind a load balancer, which is where in-process sessions and local-disk media stop working.

**Takeaway:** scale vertically first because it is cheap, and spend the headroom it buys on making the app horizontally scalable. It is a head start, not a finish line.

**Quick checks**
- Recall: in one line, when do you reach for vertical scaling?
- Why: why can vertical scaling never fix a single point of failure?
- Diagnose: you have bought headroom with a bigger box. What should you spend that time building, and why?

---

## Module 2 consolidation quiz (end of module)

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. Vertical scaling means giving the same process ____ , with no new moving parts.
2. When you raise the app's connection pool, you also raise Postgres's ____ so the pool has connections to hand out.
3. True or false: tuning in stage 02 removed the connection-pool wall. (False, explain what it did instead.)
4. As you scale vertically, the price per unit of capacity ____ .
5. In stage 02 the second wall was the ____ , not the database that was enlarged.
6. The two hard limits of vertical scaling are a ____ and a ____ .
7. Scenario: your single tuned box is pinned on CPU, the database is idle, and each upgrade costs more for less. Walk through what you conclude and what you do next, in this module's terms.
8. Scenario: a manager asks why you are not just renting a bigger server instead of doing the work to run multiple copies. Give the honest two-part answer about what a bigger server can and cannot fix.
