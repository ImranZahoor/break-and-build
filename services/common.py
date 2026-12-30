"""Constants shared across the split services (posts_core's relay and
feed_svc's worker), for the `timeline:writes` saga that replaces the 4c
monolith's single-process fanout with a producer (posts-core, which owns
the social graph) and a consumer (feed-worker, which does not).

This is a separate stream/group from `echo.queue.FANOUT_STREAM`/
`FANOUT_GROUP` -- those remain the 4c monolith worker's, untouched.
"""

TIMELINE_WRITES_STREAM = "timeline:writes"
TIMELINE_WRITES_GROUP = "feed-workers"
