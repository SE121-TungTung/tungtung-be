"""Redis-backed Circuit Breaker with fast httpx timeouts for tungtung-recommendation.

Prevents the legacy 90s x 3 (~285s) hang when the AI microservice is cold-starting
or unreachable. Trips open for 60s so requests fall back immediately (<5ms) to the
local 6-signal DB recommendation builder.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict

import httpx

from app.core.metrics import set_circuit_breaker_state
from app.core.redis import redis_manager

logger = logging.getLogger(__name__)

CIRCUIT_OPEN_KEY = "cb:tungtung_recommendation:open"
CIRCUIT_FAIL_KEY = "cb:tungtung_recommendation:failures"
CIRCUIT_FAILURE_THRESHOLD = 2
CIRCUIT_OPEN_SECONDS = 60

AI_CONNECT_TIMEOUT = 3.0
AI_READ_TIMEOUT = 12.0
AI_WRITE_TIMEOUT = 5.0
AI_POOL_TIMEOUT = 3.0


def build_httpx_timeout() -> httpx.Timeout:
    """Return bounded timeout avoiding multi-minute stalls."""
    return httpx.Timeout(
        connect=AI_CONNECT_TIMEOUT,
        read=AI_READ_TIMEOUT,
        write=AI_WRITE_TIMEOUT,
        pool=AI_POOL_TIMEOUT,
    )


class RecommendationCircuitBreaker:
    """Async circuit breaker backed by Redis with thread-safe in-memory fallback."""

    def __init__(
        self,
        failure_threshold: int = CIRCUIT_FAILURE_THRESHOLD,
        open_seconds: int = CIRCUIT_OPEN_SECONDS,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.open_seconds = open_seconds
        self._lock = threading.Lock()
        self._mem_open_until: float = 0.0
        self._mem_failures: int = 0

    def reset_memory_state(self) -> None:
        """Reset in-memory fallback counters (primarily for unit tests)."""
        with self._lock:
            self._mem_open_until = 0.0
            self._mem_failures = 0

    def _get_redis(self):
        return getattr(redis_manager, "redis_client", None)

    async def is_open(self) -> bool:
        redis_client = self._get_redis()
        if redis_client is not None:
            try:
                val = await redis_client.get(CIRCUIT_OPEN_KEY)
                if val:
                    return True
                return False
            except Exception as exc:
                logger.warning("Circuit breaker Redis GET failed: %s; using memory fallback", exc)

        with self._lock:
            if time.monotonic() < self._mem_open_until:
                return True
            if self._mem_open_until > 0.0:
                self._mem_open_until = 0.0
                self._mem_failures = 0
            return False

    async def record_success(self) -> None:
        redis_client = self._get_redis()
        if redis_client is not None:
            try:
                await redis_client.delete(CIRCUIT_FAIL_KEY, CIRCUIT_OPEN_KEY)
            except Exception as exc:
                logger.warning("Circuit breaker Redis RESET failed: %s", exc)

        with self._lock:
            self._mem_open_until = 0.0
            self._mem_failures = 0
        set_circuit_breaker_state("recommendation", False)

    async def record_failure(self, trip_immediately: bool = False) -> bool:
        """Record a failure and return True if the circuit is now OPEN."""
        redis_client = self._get_redis()
        if redis_client is not None:
            try:
                if trip_immediately:
                    await redis_client.setex(CIRCUIT_OPEN_KEY, self.open_seconds, "1")
                    await redis_client.setex(
                        CIRCUIT_FAIL_KEY, self.open_seconds, str(self.failure_threshold)
                    )
                    set_circuit_breaker_state("recommendation", True)
                    return True
                fails = int(await redis_client.incr(CIRCUIT_FAIL_KEY))
                await redis_client.expire(CIRCUIT_FAIL_KEY, self.open_seconds)
                if fails >= self.failure_threshold:
                    await redis_client.setex(CIRCUIT_OPEN_KEY, self.open_seconds, "1")
                    set_circuit_breaker_state("recommendation", True)
                    return True
                return False
            except Exception as exc:
                logger.warning("Circuit breaker Redis FAIL update failed: %s; using memory fallback", exc)

        with self._lock:
            if trip_immediately:
                self._mem_failures = self.failure_threshold
                self._mem_open_until = time.monotonic() + self.open_seconds
                set_circuit_breaker_state("recommendation", True)
                return True
            self._mem_failures += 1
            if self._mem_failures >= self.failure_threshold:
                self._mem_open_until = time.monotonic() + self.open_seconds
                set_circuit_breaker_state("recommendation", True)
                return True
            return False

    async def get_status(self) -> Dict[str, Any]:
        redis_client = self._get_redis()
        if redis_client is not None:
            try:
                is_open_flag = bool(await redis_client.get(CIRCUIT_OPEN_KEY))
                ttl = int(await redis_client.ttl(CIRCUIT_OPEN_KEY)) if is_open_flag else 0
                raw_fails = await redis_client.get(CIRCUIT_FAIL_KEY)
                return {
                    "is_open": is_open_flag,
                    "open_seconds_remaining": max(0, ttl),
                    "failure_count": int(raw_fails) if raw_fails else 0,
                    "backend": "redis",
                }
            except Exception as exc:
                logger.warning("Circuit breaker Redis STATUS failed: %s", exc)

        with self._lock:
            rem = max(0, int(round(self._mem_open_until - time.monotonic())))
            return {
                "is_open": rem > 0,
                "open_seconds_remaining": rem,
                "failure_count": self._mem_failures,
                "backend": "memory",
            }


recommendation_cb = RecommendationCircuitBreaker()
