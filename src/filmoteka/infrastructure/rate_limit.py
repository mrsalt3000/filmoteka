"""Fixed-window rate limiting with Redis backend and in-memory fallback."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, status
from redis import Redis as RedisClient
from redis.exceptions import RedisError

from filmoteka.infrastructure.settings import settings

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    retry_after: int
    count: int


class RateLimiter:
    """Fixed-window counter keyed by scope+identifier.

    Redis keeps counters shared across processes/replicas. If Redis is not
    configured (tests) or unavailable, an in-process fallback keeps the
    service protected and alive instead of failing the request.
    """

    def __init__(
        self,
        *,
        redis_enabled: bool = True,
        redis_url: str | None = None,
        redis_timeout: float = 1.0,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self._redis_enabled = redis_enabled
        self._redis_url = redis_url
        self._redis_timeout = redis_timeout
        self._time = time_fn
        self._client: Any | None = None
        self._client_url: str | None = None
        self._lock = threading.Lock()
        self._memory: dict[str, tuple[int, float]] = {}

    def _get_client(self) -> Any | None:
        if not self._redis_enabled:
            return None
        url = self._redis_url or str(settings.redis_url)
        with self._lock:
            if self._client is None or self._client_url != url:
                self._client = RedisClient.from_url(
                    url,
                    socket_timeout=self._redis_timeout,
                    socket_connect_timeout=self._redis_timeout,
                    decode_responses=True,
                )
                self._client_url = url
            return self._client

    @staticmethod
    def _redis_key(key: str, window_seconds: int, now: float) -> str:
        bucket = int(now // window_seconds)
        return f"filmoteka:rl:{key}:{bucket}"

    def hit(self, key: str, limit: int, window_seconds: int) -> RateLimitResult:
        if limit <= 0:
            return RateLimitResult(True, 0, 0)
        now = self._time()
        client: Any | None = None
        try:
            client = self._get_client()
        except Exception:  # pragma: no cover - defensive
            client = None
        if client is not None:
            try:
                redis_key = self._redis_key(key, window_seconds, now)
                pipe = client.pipeline()
                pipe.incr(redis_key)
                pipe.expire(redis_key, window_seconds + 5)
                count = int(pipe.execute()[0])
                if count > limit:
                    ttl = client.ttl(redis_key)
                    retry_after = max(1, int(ttl)) if ttl and ttl > 0 else window_seconds
                    return RateLimitResult(False, retry_after, count)
                return RateLimitResult(True, 0, count)
            except (RedisError, OSError, ValueError, TypeError) as exc:
                _logger.warning(
                    "Rate limiter Redis unavailable, using memory fallback: %s", exc
                )
        return self._hit_memory(key, limit, window_seconds, now)

    def _hit_memory(
        self, key: str, limit: int, window_seconds: int, now: float
    ) -> RateLimitResult:
        bucket = int(now // window_seconds)
        memory_key = f"{key}:{bucket}"
        reset_at = (bucket + 1) * window_seconds
        with self._lock:
            # Occasionally prune expired buckets so memory stays bounded.
            if len(self._memory) > 10_000:
                self._memory = {
                    k: v for k, v in self._memory.items() if v[1] > now
                }
            count, _ = self._memory.get(memory_key, (0, reset_at))
            count += 1
            self._memory[memory_key] = (count, reset_at)
        if count > limit:
            retry_after = max(1, int(reset_at - now) + 1)
            return RateLimitResult(False, retry_after, count)
        return RateLimitResult(True, 0, count)

    def clear(self, key: str) -> None:
        """Reset a counter for *key* (used after a successful login)."""
        # Window length is unknown here; remove any memory buckets for this key.
        prefix = f"{key}:"
        with self._lock:
            for memory_key in [
                k for k in self._memory if k.startswith(prefix)
            ]:
                del self._memory[memory_key]
        if not self._redis_enabled:
            return
        try:
            client = self._get_client()
            if client is None:
                return
            pattern = f"filmoteka:rl:{key}:*"
            for redis_key in client.scan_iter(match=pattern, count=100):
                client.delete(redis_key)
        except (RedisError, OSError, ValueError, TypeError):
            return


limiter = RateLimiter()


def enforce_rate_limit(
    scope: str,
    identifier: str,
    *,
    limit: int,
    window_seconds: int,
) -> None:
    """Raise HTTP 429 with Retry-After when the limit for key is exceeded."""
    if not settings.rate_limit_enabled_effective:
        return
    result = limiter.hit(f"{scope}:{identifier}", limit, window_seconds)
    if not result.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests, try again later",
            headers={"Retry-After": str(result.retry_after)},
        )


def reset_rate_limit(scope: str, identifier: str) -> None:
    if not settings.rate_limit_enabled_effective:
        return
    limiter.clear(f"{scope}:{identifier}")
