"""Locust load test for Echo.

`EchoUser` signs up a fresh user, creates a post, reads the feed, and then
hammers `POST /drops/{id}/claim` on a single low-capacity Drop -- the
deliberate race in `routers/drops.py` (Task 7) means concurrent claimants
can collide on the same `claimed_count` read as load climbs, which is part
of the point of this load test alongside the plain resource-saturation
break.

The target Drop is created exactly once, in the `test_start` event handler
below, before any `EchoUser` spawns -- NOT lazily from inside `on_start`.
(An earlier version created it from the first user to reach `on_start`,
but Locust spins up many greenlets concurrently, so several of them could
read the "no drop yet" state before any of them wrote it back: the same
check-then-act race the claim endpoint has, just one layer up. Creating it
once in `test_start`, which Locust guarantees runs before user spawning
starts, avoids that.)

Run against the compose stack:

    uv run locust -f loadtests/locustfile.py --host http://localhost:8000

or headless, e.g. ramping to 300 users over 60s:

    uv run locust -f loadtests/locustfile.py --host http://localhost:8000 \\
        --headless -u 300 -r 50 -t 60s --csv loadtests/results
"""

import random
import uuid

import requests
from locust import HttpUser, between, events, task

_DROP_ID: int | None = None
_DROP_CAPACITY = 20


@events.test_start.add_listener
def _create_drop(environment, **kwargs) -> None:
    """Create the single target Drop before any EchoUser spawns.

    Runs once, synchronously, in the main process -- no concurrency, so no
    race here (unlike creating it from `on_start`).
    """
    global _DROP_ID

    host = environment.host
    username = f"locust_setup_{uuid.uuid4().hex[:12]}"
    password = "loadtest123"

    requests.post(
        f"{host}/auth/signup", json={"username": username, "password": password}
    )
    login = requests.post(
        f"{host}/auth/login", json={"username": username, "password": password}
    )
    r = requests.post(
        f"{host}/drops",
        json={"title": "Saturation drop", "capacity": _DROP_CAPACITY},
        cookies=login.cookies,
    )
    r.raise_for_status()
    _DROP_ID = r.json()["id"]


class EchoUser(HttpUser):
    """Signs up, posts, reads the feed, then hammers a low-capacity Drop claim."""

    wait_time = between(0.1, 1.0)

    def on_start(self) -> None:
        username = f"locust_{uuid.uuid4().hex[:16]}"
        password = "loadtest123"

        self.client.post(
            "/auth/signup", json={"username": username, "password": password}
        )
        self.client.post(
            "/auth/login", json={"username": username, "password": password}
        )

    @task(3)
    def create_post(self) -> None:
        self.client.post(
            "/posts",
            data={"body": f"hello from load test {random.randint(0, 1_000_000)}"},
        )

    @task(5)
    def read_feed(self) -> None:
        self.client.get("/feed")

    @task(10)
    def claim_drop(self) -> None:
        if _DROP_ID is None:
            return
        # Expect this to start returning 409 (sold out, or already claimed
        # by this same user) once claimed_count reaches capacity -- that's
        # the endpoint working as designed, not a Locust failure. A true
        # 5xx (the process falling over under load) is the only thing we
        # want counted as a failure here.
        with self.client.post(f"/drops/{_DROP_ID}/claim", catch_response=True) as resp:
            if resp.status_code >= 500:
                resp.failure(f"server error: {resp.status_code}")
            else:
                resp.success()
