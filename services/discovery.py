"""Minimal, env-backed service discovery for the split.

`resolve(service)` maps a logical service name ("posts-core", "feed-svc")
to its base URL by reading the same POSTS_CORE_URL/FEED_SVC_URL
environment variables gateway/config.py and feed_svc/config.py already
read -- this module doesn't introduce a new registry, it's just the one
place the gateway asks "where is X" instead of importing the URL
constants directly.

A real deployment resolves service names through something that actually
tracks live instances -- DNS (a headless Kubernetes Service, or a plain
A/SRV record), Consul, etcd, or a service mesh's sidecar -- instead of a
hardcoded dict read once from the environment. For a two-service split,
an env var per service is the smallest thing that could work.
"""

import os

POSTS_CORE_URL = os.environ.get("POSTS_CORE_URL", "http://posts-core:8000")
FEED_SVC_URL = os.environ.get("FEED_SVC_URL", "http://feed-svc:8000")

KNOWN = {"posts-core": POSTS_CORE_URL, "feed-svc": FEED_SVC_URL}


def resolve(service: str) -> str:
    """Return the base URL for a known service name."""
    try:
        return KNOWN[service]
    except KeyError:
        raise ValueError(f"unknown service: {service}") from None
