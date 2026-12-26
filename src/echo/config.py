"""Application settings, loaded from environment variables / .env."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str
    # Read-replica URL (see docker-compose.yml's "db-replica" service).
    # None (the default) means "no replica" -- reads fall back to the
    # primary, so single-database behavior is unchanged. Set this to route
    # read-only endpoints at a streaming replica instead.
    replica_database_url: str | None = None
    media_dir: Path = Path("media")
    max_upload_bytes: int = 5_000_000
    db_pool_size: int = Field(default=5, gt=0)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout: int = Field(default=30, gt=0)
    # Postgres statement_timeout in milliseconds, applied to connections on
    # both the primary and read engines. 0 (the default) means no timeout --
    # existing behavior is unchanged. Non-zero bounds how long a query may
    # run before Postgres cancels it and returns the connection to the pool,
    # so one slow query can't hold a connection (and starve the pool) for
    # its whole duration.
    db_statement_timeout_ms: int = Field(default=0, ge=0)

    # Session backend: "memory" is the stage-01 in-process dict, used by
    # default so the horizontal break stays reproducible for teaching.
    # "redis" is the stateless fix (see sessions.py); the horizontal compose
    # profile sets SESSION_BACKEND=redis. redis_url's default points at the
    # compose "redis" service; for local (non-docker) runs against a redis
    # on the host, use redis://localhost:6379/0 instead.
    session_backend: Literal["memory", "redis"] = "memory"
    redis_url: str = "redis://redis:6379/0"

    # Media backend: "local" is the stage-01 per-instance disk (see
    # media.py), kept as the default so the horizontal break (an upload
    # invisible to a different instance) stays reproducible for teaching.
    # "s3" is the fix -- MinIO/S3-compatible object storage shared by every
    # instance; the horizontal compose profile sets MEDIA_BACKEND=s3. The
    # s3_* defaults point at the compose "minio" service.
    media_backend: Literal["local", "s3"] = "local"
    s3_endpoint_url: str | None = "http://minio:9000"
    s3_bucket: str = "echo-media"
    s3_access_key: str = "echo"
    s3_secret_key: str = "echo-media-secret"
    s3_region: str = "us-east-1"

    # Cache-aside read-through layer (see cache.py), backed by the same
    # Redis as sessions (`redis_url`). Off by default so behavior -- and
    # every test written before this stage -- is unchanged; a load-bearing
    # stage profile can set CACHE_ENABLED=true. cache_ttl_seconds bounds how
    # long a cached value may be served before a miss forces a reload.
    cache_enabled: bool = False
    cache_ttl_seconds: int = Field(default=60, gt=0)
    # How long a "not found" (e.g. a missing post id) is cached -- see
    # cache.py's negative caching. Deliberately much shorter than
    # cache_ttl_seconds: it bounds how long a request for a key that later
    # becomes real could be denied from the cache instead of the database.
    cache_negative_ttl_seconds: int = Field(default=5, gt=0)

    # Fan-out-on-write for the feed (see queue.py/timeline.py/worker.py),
    # on the same Redis as sessions/cache (`redis_url`). Off by default so
    # `GET /feed` stays the stage-01 read-time join and -- as with
    # cache_enabled -- every test written before this stage is unchanged.
    # When on, `POST /posts` enqueues a fanout job instead of doing the
    # work inline, and `GET /feed` reads the precomputed timeline a worker
    # (worker.py) maintains instead of running the join.
    fanout_enabled: bool = False
    # Cap on each user's precomputed timeline (a Redis sorted set): the
    # most recent timeline_max_len posts are kept, older entries are
    # trimmed on every write (see timeline.py's add_to_timeline).
    timeline_max_len: int = Field(default=800, gt=0)
    # How long (ms) a fanout job may sit read-but-unacked in the consumer
    # group's Pending Entries List before run_worker's reclaim pass
    # (queue.claim_stale, XAUTOCLAIM) treats it as abandoned -- crashed
    # worker or a handler that raised -- and hands it to another consumer
    # to retry. Long enough that a job still being actively worked isn't
    # double-processed by a second consumer picking it up prematurely.
    fanout_claim_idle_ms: int = Field(default=30_000, gt=0)
    # How many times a fanout job's handler may run and fail (one XREADGROUP
    # delivery plus every later XAUTOCLAIM reclaim) before it is treated as a
    # poison message -- one whose handler will never succeed. The delivery
    # right after this bound is the one that moves it to the
    # dead-letter stream instead of being retried again (see queue.py's
    # dead_letter/get_delivery_count and worker.py's _handle). Without this
    # bound, a message whose handler always raises would be retried
    # forever and, worse, sit at the head of the group's Pending Entries
    # List blocking every later message from ever being reclaimed.
    fanout_max_attempts: int = Field(default=5, gt=0)

    # How POST /drops/{id}/claim guards capacity. "naive" is the stage-01
    # raced check-then-act (read claimed_count, compare, insert+increment),
    # kept as default so the oversell break stays reproducible for teaching
    # and every pre-04d test is unchanged. "row_lock" takes a SELECT ... FOR
    # UPDATE on the drop row first; "atomic" uses a single conditional UPDATE.
    # See drops_service.py and docs/stages/stage-04d-concurrency.md.
    drop_claim_strategy: Literal["naive", "row_lock", "atomic"] = "naive"

    # Single-node Redis distributed lock for coordinating work across app
    # instances (see locking.py), off by default and NOT in the claim path --
    # for a single transactional database the row_lock/atomic strategies are
    # the right fix; this is the teaching payload for 4d.4 (distributed
    # locks, fencing tokens, zombie writes); drop_lock_ttl_ms is the lease
    # length.
    drop_lock_enabled: bool = False
    drop_lock_ttl_ms: int = Field(default=10_000, gt=0)

    # Horizontal database sharding (see sharding.py). Empty (the default)
    # means a single database -- every query uses the existing
    # primary/replica engines unchanged, so every pre-4e test is
    # unaffected. A non-empty list of N DSNs activates ShardRouter, which
    # routes user-keyed rows to a shard by consistent hashing; see
    # docs/stages/stage-04e-sharding.md.
    shard_database_urls: list[str] = Field(default_factory=list)

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


@lru_cache
def get_settings() -> Settings:
    return Settings()
