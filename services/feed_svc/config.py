"""feed-svc configuration: plain environment variables, not echo.config's
pydantic Settings -- feed-svc is a separate service with its own topology
(Redis + posts-core's URL), not another consumer of the monolith's config.
"""

import os

REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
POSTS_CORE_URL = os.environ.get("POSTS_CORE_URL", "http://posts-core:8000")
