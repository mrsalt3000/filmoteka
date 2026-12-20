"""Unit tests for fixed-window rate limiter and fallback behaviour."""

from __future__ import annotations

import pytest

from filmoteka.infrastructure.rate_limit import RateLimiter
from filmoteka.infrastructure.settings import settings


class TestRateLimiterMemory:
    def test_allows_up_to_limit_then_blocks_with_retry_after(self) -> None:
        limiter = RateLimiter(redis_enabled=False, time_fn=lambda: 100.0)
        assert limiter.hit("k", 2, 60).allowed is True
        assert limiter.hit("k", 2, 60).allowed is True
        blocked = limiter.hit("k", 2, 60)
        assert blocked.allowed is False
        assert blocked.retry_after >= 1

    def test_window_reset_allows_again(self) -> None:
        now = [100.0]
        limiter = RateLimiter(redis_enabled=False, time_fn=lambda: now[0])
        assert limiter.hit("k", 1, 60).allowed is True
        assert limiter.hit("k", 1, 60).allowed is False
        now[0] = 161.0
        assert limiter.hit("k", 1, 60).allowed is True

    def test_keys_are_isolated(self) -> None:
        limiter = RateLimiter(redis_enabled=False, time_fn=lambda: 100.0)
        assert limiter.hit("a", 1, 60).allowed is True
        assert limiter.hit("a", 1, 60).allowed is False
        assert limiter.hit("b", 1, 60).allowed is True

    def test_clear_resets_counter(self) -> None:
        limiter = RateLimiter(redis_enabled=False, time_fn=lambda: 100.0)
        limiter.hit("a", 1, 60)
        assert limiter.hit("a", 1, 60).allowed is False
        limiter.clear("a")
        assert limiter.hit("a", 1, 60).allowed is True

    def test_disabled_when_effective_flag_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from filmoteka.infrastructure.rate_limit import enforce_rate_limit

        monkeypatch.setattr(settings, "environment", "development")
        monkeypatch.setattr(settings, "rate_limit_enabled", False)
        for _ in range(5):
            enforce_rate_limit("scope", "x", limit=1, window_seconds=60)


class TestRateLimiterRedisFallback:
    def test_unavailable_redis_falls_back_to_memory(self) -> None:
        limiter = RateLimiter(
            redis_enabled=True,
            redis_url="redis://127.0.0.1:1/0",
            redis_timeout=0.05,
            time_fn=lambda: 100.0,
        )
        assert limiter.hit("k", 1, 60).allowed is True
        assert limiter.hit("k", 1, 60).allowed is False

    def test_redis_client_success_path(self) -> None:
        class FakePipeline:
            def __init__(self, redis: FakeRedis) -> None:
                self.redis = redis

            def incr(self, key: str) -> None:
                self.redis.counts[key] = self.redis.counts.get(key, 0) + 1

            def expire(self, key: str, seconds: int) -> None:
                self.redis.expires[key] = seconds

            def execute(self) -> list[int]:
                key = next(iter(self.redis.counts))
                return [self.redis.counts[key]]

        class FakeRedis:
            def __init__(self) -> None:
                self.counts: dict[str, int] = {}
                self.expires: dict[str, int] = {}

            def pipeline(self) -> FakePipeline:
                return FakePipeline(self)

            def ttl(self, key: str) -> int:
                return 42

            def scan_iter(self, match: str, count: int = 100) -> list[str]:
                return []

            def delete(self, key: str) -> None:
                pass

        fake = FakeRedis()
        limiter = RateLimiter(redis_enabled=False, time_fn=lambda: 100.0)
        limiter._get_client = lambda: fake  # type: ignore[method-assign]
        assert limiter.hit("k", 1, 60).allowed is True
        blocked = limiter.hit("k", 1, 60)
        assert blocked.allowed is False
        assert blocked.retry_after == 42
        assert any("filmoteka:rl:k:" in key for key in fake.counts)
