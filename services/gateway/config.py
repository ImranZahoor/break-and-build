"""gateway configuration: environment variables for the two upstream
service URLs, plus how to build the session store the gateway validates
the `echo_session` cookie against.

POSTS_CORE_URL/FEED_SVC_URL ARE the service registry here -- discovery is
just an env-configured host:port per service, not an actual service
registry deployment (no Consul/etcd for a two-service split).
"""

import os

POSTS_CORE_URL = os.environ.get("POSTS_CORE_URL", "http://posts-core:8000")
FEED_SVC_URL = os.environ.get("FEED_SVC_URL", "http://feed-svc:8000")
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")


def build_session_store():
    """Build the SessionStore the gateway validates sessions against.

    Reuses echo.config's real Settings (get_settings()) rather than
    constructing a bare Settings() -- Settings.database_url has no
    default, so a from-scratch Settings() would need one supplied just to
    satisfy validation even though the gateway never touches Postgres.
    Reading the real settings sidesteps that and picks up whatever the
    monolith's own .env/environment already has configured.

    Only session_backend/redis_url are overridden (forced to "redis"),
    so make_session_store() returns the Redis-backed store that shares
    state with posts-core's own session store when posts-core is run
    with SESSION_BACKEND=redis -- the gateway's cookie validation and
    posts-core's login/signup are reading and writing the same tokens.
    """
    from echo.config import get_settings
    from echo.sessions import make_session_store

    settings = get_settings().model_copy(
        update={"session_backend": "redis", "redis_url": REDIS_URL}
    )
    return make_session_store(settings)
