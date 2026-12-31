"""feed-svc configuration: plain environment variables, not echo.config's
pydantic Settings -- feed-svc is a separate service with its own topology
(Redis + posts-core's URL), not another consumer of the monolith's config.
"""

import os

REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
POSTS_CORE_URL = os.environ.get("POSTS_CORE_URL", "http://posts-core:8000")

HYDRATE_TIMEOUT_SECONDS = float(os.environ.get("HYDRATE_TIMEOUT_SECONDS", "2.0"))
BREAKER_FAIL_THRESHOLD = int(os.environ.get("BREAKER_FAIL_THRESHOLD", "5"))
BREAKER_RESET_SECONDS = float(os.environ.get("BREAKER_RESET_SECONDS", "10.0"))
