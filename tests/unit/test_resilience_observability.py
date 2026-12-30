"""Unit tests for Observability, Atomic Rate Limiting, Circuit Breaker, and Sync Cache."""

import asyncio
import pytest

from app.core.cache import cache_clear_memory, cache_delete, cache_get_json, cache_set_json
from app.core.circuit_breaker import ServiceCircuitBreaker
from app.core.exceptions import APIException
from app.core.rate_limit import RateLimiter, _memory_store


@pytest.mark.asyncio
async def test_circuit_breaker_trips_and_recovers_in_memory(monkeypatch):
    from app.core import circuit_breaker as cb_mod

    monkeypatch.setattr(cb_mod.redis_manager, "redis_client", None)
    cb = ServiceCircuitBreaker("unit_test_ai", failure_threshold=3, open_seconds=10)
    cb.reset_memory_state()

    assert await cb.is_open() is False
    assert await cb.record_failure() is False
    assert await cb.record_failure() is False
    assert await cb.record_failure() is True
    assert await cb.is_open() is True

    status = await cb.get_status()
    assert status["is_open"] is True
    assert status["failure_count"] == 3
    assert status["backend"] == "memory"

    await cb.record_success()
    assert await cb.is_open() is False


@pytest.mark.asyncio
async def test_rate_limiter_atomic_concurrency_in_memory(monkeypatch):
    from app.core import rate_limit as rl_mod

    monkeypatch.setattr(rl_mod.redis_manager, "redis_client", None)
    _memory_store.clear()

    limiter = RateLimiter(resource="unit_concurrency", default_limit=10, period_seconds=60, by_ip=True)

    async def hit():
        try:
            await limiter.check_and_consume("10.0.0.1")
            return "allowed"
        except APIException as exc:
            assert exc.status_code == 429
            assert exc.details["retry_after"] >= 1
            return "blocked"

    results = await asyncio.gather(*[hit() for _ in range(30)])
    assert results.count("allowed") == 10
    assert results.count("blocked") == 20


def test_sync_cache_fallback_roundtrip(monkeypatch):
    from app.core import cache as cache_mod

    monkeypatch.setattr(cache_mod, "_get_sync_redis", lambda: None)
    cache_clear_memory()

    assert cache_get_json("test:key") is None
    cache_set_json("test:key", {"courses": [1, 2, 3]}, ttl_seconds=60)
    assert cache_get_json("test:key") == {"courses": [1, 2, 3]}
    cache_delete("test:key")
    assert cache_get_json("test:key") is None
