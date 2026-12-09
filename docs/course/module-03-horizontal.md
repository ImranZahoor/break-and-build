# Module 3: Horizontal scaling (recording pack)

Format: outline plus exact demo steps. You narrate from the outline. The demo steps are grounded in the real stage-03 Echo repo.

Record this module from the stage-03 code:

```
git checkout stage-03-horizontal
uv sync
```

Run the load-balanced stack with the horizontal compose profile, which serves the app through nginx at http://localhost:8088:

```
docker compose -f docker-compose.yml -f docker-compose.horizontal.yml \
  up -d db redis minio app1 app2 nginx
```

This is the signature module. We run several copies of Echo behind a load balancer, which immediately breaks the two assumptions we left in on purpose, then we fix them by getting state out of the process. The backends are pluggable, so you can switch the break on and off on camera.

Module target: about 3 hours across 6 topics.

---

## 3.1 Running several copies of Echo behind a load balancer (25 min)

**Goal:** the learner can put a load balancer in front of multiple app instances and explain what it does.

**Cold open:** "Vertical scaling ran out. The only way past one machine is more than one. So we put a load balancer in front and run two copies of Echo. Watch what happens."

**Outline**
- Horizontal scaling means running more than one copy of the app and spreading traffic across them. More copies, not a bigger copy.
- A load balancer sits in front and sends each request to one of the instances. For Echo that is nginx in front of app1 and app2.
- The default way it spreads traffic is round robin: first request to app1, next to app2, and so on. No instance is special.
- This is the move that gets past the single point of failure and the ceiling, because now there is more than one of everything. In theory. In practice, the app was not ready for it, which is the next topic.

**On screen / demo steps**
1. Show `ops/nginx.conf`: the `upstream` block with app1 and app2 as two servers, and the proxy settings.
2. Bring up the horizontal stack and confirm both app instances are serving by hitting the load balancer repeatedly and watching the logs alternate:
   ```
   for i in $(seq 1 6); do curl -s http://localhost:8088/healthz; echo; done
   docker compose -f docker-compose.yml -f docker-compose.horizontal.yml logs app1 app2 | tail
   ```
3. Point out in the logs that requests land on app1, then app2, then app1: that is round robin.

**Takeaway:** horizontal scaling runs more than one copy behind a load balancer that spreads requests across them. This is the move past the single point of failure, if the app is ready for it.

**Quick checks**
- Recall: what does a load balancer do, in one sentence?
- Why: why is horizontal scaling the move that can fix a single point of failure when vertical cannot?
- Diagnose: you have two instances but every request still hits app1. Name one thing you would check in the load balancer config.

---

## 3.2 The break: logged out at random, and images that go missing (25 min)

**Goal:** the learner can reproduce and explain the break that multiple instances cause.

**Cold open:** "We did not change a line of app code, we just ran two copies. And now our users are being logged out at random and their images vanish half the time. Let me show you, and then let me show you why."

**Outline**
- The symptom: log in, and roughly every other request says you are not logged in. Upload an image, and it loads about half the time and 404s the other half.
- The cause is the same for both: per-process state. The session lives in the memory of the one instance that created it, and the uploaded file lives on the disk of the one instance that received it. The other instance has never heard of either.
- Round robin guarantees you will land on the other instance soon, which is exactly when the state is missing.
- This is the bill for the stage-01 assumptions coming due. We knew sessions-in-memory and media-on-disk would not survive a second instance. Now they do not.

**On screen / demo steps**
1. Log in through the load balancer and keep the cookie, then hit `/me` in a loop and show the 401s and 200s alternating:
   ```
   curl -c cookies.txt -X POST http://localhost:8088/auth/login -H 'content-type: application/json' -d '{"username":"mia","password":"secret123"}'
   for i in $(seq 1 6); do curl -s -o /dev/null -w "%{http_code}\n" -b cookies.txt http://localhost:8088/me; done
   ```
2. Post an image, then request it in a loop and show the 404s and 200s alternating. Prove the file exists on only one instance:
   ```
   docker compose -f docker-compose.yml -f docker-compose.horizontal.yml exec app1 ls media/
   docker compose -f docker-compose.yml -f docker-compose.horizontal.yml exec app2 ls media/
   ```
3. Say it plainly: the session is in app1's memory, the file is on app1's disk, and app2 has neither. The fix is to get that state out of the process.

**Takeaway:** the break is per-process state. Sessions in memory and files on local disk are invisible to the other instances, and round robin finds that gap immediately.

**Quick checks**
- Recall: what two pieces of per-process state cause the break?
- Why: why does round robin make the break show up so quickly?
- Diagnose: a user reports being logged out every few clicks right after you scaled to three instances. What is your first hypothesis?

---

## 3.3 Making Echo stateless, and deciding where sessions should live (35 min)

**Goal:** the learner can externalize session state and reason about where sessions should live.

**Cold open:** "The fix for the random logout is to stop keeping the session in one instance's head. The session has to live somewhere every instance can reach. Let us decide where, and wire it up."

**Outline**
- Stateless does not mean no state. It means the instances hold no state that another instance needs. The session moves out of process to a shared place.
- Two honest options, with tradeoffs. A shared session store like Redis: every instance reads and writes the same store, easy to reason about, and you can revoke a session instantly, but it is a new dependency every request touches. Or signed tokens like JWT: no shared store at all, the token carries the identity, but you cannot easily revoke one and the token travels on every request.
- Echo's choice for this stage is a shared store (Redis), because it makes the externalize-the-state lesson concrete and it introduces exactly the kind of shared dependency the next topics are about. The code keeps a `SessionStore` interface so the backend is pluggable.
- The payoff: a session created on app1 is now readable on app2, because both read the same Redis.

**On screen / demo steps**
1. Show `src/echo/sessions.py`: the `SessionStore` interface with an in-memory backend (the stage-01 default, which breaks) and a Redis backend (the fix), selected by `SESSION_BACKEND`.
2. The horizontal profile already sets `SESSION_BACKEND=redis`. Repeat the login-then-loop-`/me` test from 3.2 and show it is now 200 every time.
3. Prove the session is shared, not duplicated. Show the token in Redis:
   ```
   docker compose -f docker-compose.yml -f docker-compose.horizontal.yml exec redis redis-cli DBSIZE
   ```
4. Name the tradeoff on screen: we fixed random logout by adding a shared dependency that every request now touches. Hold that thought for topic 3.6.

**Takeaway:** stateless means the instances hold no state another instance needs. Move the session to a shared store so any instance can serve any request, and know the tradeoff you just took on: a new shared dependency.

**Quick checks**
- Recall: what does stateless actually mean here?
- Why: name one advantage and one cost of a shared session store versus signed tokens.
- Diagnose: after moving sessions to Redis, logins work across instances but every request is now slightly slower. What did you trade for correctness?

---

## 3.4 Storing uploads somewhere every server can reach (30 min)

**Goal:** the learner can move file storage off local disk to shared object storage.

**Cold open:** "Same disease, second symptom. The uploaded image is on one instance's disk. The fix is the same idea as sessions: put the file somewhere every instance can reach."

**Outline**
- The break again: local disk is per-instance. The fix is shared storage that all instances read and write.
- Object storage is the standard answer: an S3-compatible store that every instance talks to over the network. Locally we use MinIO, which speaks the same API as S3.
- The validation stays the same and stays above the storage: an upload is still checked for being an image and for size before anything is written, on either backend. And a crafted key cannot be used to read outside the bucket, the same safety the local path had.
- Echo keeps a `MediaStore` interface, local disk or S3, selected by `MEDIA_BACKEND`, so the break and the fix are a setting apart.

**On screen / demo steps**
1. Show `src/echo/media.py`: the `MediaStore` interface, the local-disk backend (breaks across instances) and the S3 backend (the fix), with validation sitting above both.
2. The horizontal profile sets `MEDIA_BACKEND=s3`. Repeat the image test from 3.2 and show it now loads from either instance.
3. Prove the object is in shared storage, not on one instance's disk:
   ```
   docker compose -f docker-compose.yml -f docker-compose.horizontal.yml exec minio mc ls local/echo-media
   ```
4. Re-run the non-image and oversized upload checks against the S3 backend to show the 415 and 413 still fire before anything is stored.

**Takeaway:** move file storage to a shared object store that every instance can reach, and keep the image and size validation above the backend so it applies no matter where the bytes land.

**Quick checks**
- Recall: why does local-disk media break across instances?
- Why: why does validation live above the store rather than inside each backend?
- Diagnose: after switching to S3, a non-image upload still needs to be rejected with a 415. Where does that check have to run?

---

## 3.5 How the load balancer decides, and why sticky sessions bite you (30 min)

**Goal:** the learner understands load-balancer routing and why sticky sessions are the wrong shortcut.

**Cold open:** "There was a tempting shortcut back in topic 3.2. We could have told the load balancer to always send a user to the same instance, and the logout would have gone away. Let me show you why that shortcut is a trap."

**Outline**
- How the load balancer decides: round robin by default, plus health checks, so a dead instance is taken out of rotation and stops receiving traffic.
- The sticky-sessions shortcut: pin each user to one instance so their in-memory session is always there. It makes the symptom disappear without fixing the cause.
- Why it bites. Load pins unevenly, so one instance gets hammered while another is idle. When that instance deploys or crashes, every user pinned to it loses their session anyway. And autoscaling cannot move users off a busy instance. You have traded a clean fix for a pile of operational problems.
- The rule: stickiness is the signal that state is still trapped in the process. The real fix is the one we did, make the app stateless, and then the load balancer is free to send any request anywhere.

**On screen / demo steps**
1. Show the `upstream` block and the health-check settings in `ops/nginx.conf` (the `max_fails` and `fail_timeout` that take a dead instance out of rotation).
2. Demonstrate failover: stop one instance during a request loop against the load balancer and show every request still succeeds because the other instance picks up.
   ```
   docker compose -f docker-compose.yml -f docker-compose.horizontal.yml stop app2
   for i in $(seq 1 20); do curl -s -o /dev/null -w "%{http_code} " http://localhost:8088/me -b cookies.txt; done; echo
   ```
3. Slide: the sticky-sessions shortcut and its three costs (uneven load, lost sessions on deploy or crash, no autoscaling). Contrast with the stateless fix we actually shipped.

**Takeaway:** the load balancer round-robins and uses health checks to route around dead instances. Sticky sessions hide the symptom and cost you even load, deploy safety, and autoscaling. Stickiness is a sign state is still trapped in the process.

**Quick checks**
- Recall: what does a health check let the load balancer do?
- Why: name two problems sticky sessions create.
- Diagnose: someone proposes sticky sessions to fix a logout bug. What does that tell you about where the state still lives?

---

## 3.6 The new weak spots we just created, and adding redundancy (25 min)

**Goal:** the learner can name the new single points of failure horizontal scaling introduced and how redundancy addresses them.

**Cold open:** "We fixed the app, but we did not get something for nothing. We added three new things that every request now depends on. If any one of them is alone, we just moved the single point of failure, we did not remove it."

**Outline**
- Horizontal scaling is not free. We added three shared dependencies: the load balancer, the Redis session store, and the object store. Every request now relies on all three.
- Each one is a new single point of failure if it stands alone. The load balancer is now the front door, so if it dies, everything is down. Redis holds every session, so if it dies, everyone is logged out. The object store holds every image.
- Redundancy is the answer, one per dependency. More than one load balancer behind a floating address. Redis in a replicated or clustered setup so a replica can take over. An object store that is itself multi-node.
- The honest summary of the stage: we removed the app's single point of failure and took on three new dependencies, each of which now needs its own redundancy. That is the real shape of a scaled system, and it is a deliberate trade, not a free win.

**On screen / demo steps**
1. Draw or show the topology: load balancer, two app instances, Redis, object store. Circle the three new shared pieces and label each as a single point of failure if alone.
2. Open `docs/stages/stage-03-horizontal.md` to the section on the new dependencies and read the redundancy mechanism for each (multiple load balancers with a floating address, Redis replication or clustering, a multi-node object store).
3. Write the stage-03 tradeoff-ledger entry live: gained, several copies and no app single point of failure; paid, three new shared dependencies that each need redundancy; would not do, ship any one of them as a lone instance in production.

**Takeaway:** horizontal scaling removes the app's single point of failure and adds three new shared dependencies, the load balancer, Redis, and the object store, each of which needs its own redundancy. It is a deliberate trade, not a free win.

**Quick checks**
- Recall: name the three new shared dependencies this stage introduced.
- Why: why is adding Redis both the fix for logout and a new risk?
- Diagnose: your load-balanced app is live but Redis is a single instance. What happens if it dies, and what is the fix?

---

## Module 3 consolidation quiz (end of module)

Mostly auto-checkable, ending with two scenario questions graded against a model answer.

1. Horizontal scaling runs ____ copies of the app behind a ____ .
2. The random-logout and missing-image break are both caused by ____ state.
3. Stateless means the instances hold no state that ____ needs.
4. Name one advantage and one cost of a shared session store versus signed tokens.
5. Media moves from local disk to ____ so every instance can reach it.
6. Sticky sessions hide the symptom but cost you ____ , ____ , and ____ .
7. The three new single points of failure this stage introduced are ____ , ____ , and ____ .
8. Scenario: right after scaling to three instances, users are logged out every few clicks and images 404 about half the time. Diagnose both symptoms with one root cause and name the two fixes.
9. Scenario: a teammate wants to turn on sticky sessions to stop the logout reports today. Explain what that fixes, what it costs, and what the real fix is.
10. Scenario: your stateless, load-balanced app is live, but Redis and the load balancer are each a single instance. Name what each one being alone risks and the redundancy you would add for each.
