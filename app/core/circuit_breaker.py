"""Reusable Redis-backed async Circuit Breaker with thread-safe in-memory fallback.

Shared across all downstream AI microservices (chatbot, ielts_grader, recommendation)
so failure state is synchronized across multiple Uvicorn workers and reported to
Prometheus & Datadog metrics.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict

from app.core.metrics import set_circuit_breaker_state
from app.core.redis import redis_manager

logger = logging.getLogger(__name__)


class ServiceCircuitBreaker:
    """Async circuit breaker with Redis primary state + in-memory fallback."""

    def __init__(
        self,
        service_name: str,
        failure_threshold: int = 3,
        open_seconds: int = 30,
    ) -> None:
        self.service_name = service_name
        self.failure_threshold = failure_threshold
        self.open_seconds = open_seconds
        self.open_key = f"cb:{service_name}:open"
        self.fail_key = f"cb:{service_name}:failures"
        self._lock = threading.Lock()
        self._mem_open_until: float = 0.0
        self._mem_failures: int = 0

    def reset_memory_state(self) -> None:
        with self._lock:
            self._mem_open_until = 0.0
            self._mem_failures = 0
        set_circuit_breaker_state(self.service_name, False)

    def _get_redis(self):
        return getattr(redis_manager, "redis_client", None)

    async def is_open(self) -> bool:
        redis_client = self._get_redis()
        if redis_client is not None:
            try:
                val = await redis_client.get(self.open_key)
                is_open_flag = bool(val)
                set_circuit_breaker_state(self.service_name, is_open_flag)
                return is_open_flag
            except Exception as exc:
                logger.warning(
                    "CircuitBreaker[%s] Redis GET failed: %s; using memory fallback",
                    self.service_name,
                    exc,
                )

        with self._lock:
            if time.monotonic() < self._mem_open_until:
                set_circuit_breaker_state(self.service_name, True)
                return True
            if self._mem_open_until > 0.0:
                self._mem_open_until = 0.0
                self._mem_failures = 0
            set_circuit_breaker_state(self.service_name, False)
            return False

    async def record_success(self) -> None:
        redis_client = self._get_redis()
        if redis_client is not None:
            try:
                await redis_client.delete(self.fail_key, self.open_key)
            except Exception as exc:
                logger.warning("CircuitBreaker[%s] Redis RESET failed: %s", self.service_name, exc)

        with self._lock:
            self._mem_open_until = 0.0
            self._mem_failures = 0
        set_circuit_breaker_state(self.service_name, False)

    async def record_failure(self, trip_immediately: bool = False) -> bool:
        redis_client = self._get_redis()
        if redis_client is not None:
            try:
                if trip_immediately:
                    await redis_client.setex(self.open_key, self.open_seconds, "1")
                    await redis_client.setex(self.fail_key, self.open_seconds, str(self.failure_threshold))
                    set_circuit_breaker_state(self.service_name, True)
                    return True
                fails = int(await redis_client.incr(self.fail_key))
                await redis_client.expire(self.fail_key, self.open_seconds)
                if fails >= self.failure_threshold:
                    await redis_client.setex(self.open_key, self.open_seconds, "1")
                    set_circuit_breaker_state(self.service_name, True)
                    logger.warning(
                        "CircuitBreaker[%s] tripped OPEN for %ds after %d failures",
                        self.service_name,
                        self.open_seconds,
                        fails,
                    )
                    return True
                return False
            except Exception as exc:
                logger.warning(
                    "CircuitBreaker[%s] Redis FAIL update failed: %s; using memory fallback",
                    self.service_name,
                    exc,
                )

        with self._lock:
            if trip_immediately:
                self._mem_failures = self.failure_threshold
                self._mem_open_until = time.monotonic() + self.open_seconds
                set_circuit_breaker_state(self.service_name, True)
                return True
            self._mem_failures += 1
            if self._mem_failures >= self.failure_threshold:
                self._mem_open_until = time.monotonic() + self.open_seconds
                set_circuit_breaker_state(self.service_name, True)
                return True
            return False

    async def get_status(self) -> Dict[str, Any]:
        redis_client = self._get_redis()
        if redis_client is not None:
            try:
                is_open_flag = bool(await redis_client.get(self.open_key))
                ttl = int(await redis_client.ttl(self.open_key)) if is_open_flag else 0
                raw_fails = await redis_client.get(self.fail_key)
                return {
                    "service": self.service_name,
                    "is_open": is_open_flag,
                    "open_seconds_remaining": max(0, ttl),
                    "failure_count": int(raw_fails) if raw_fails else 0,
                    "backend": "redis",
                }
            except Exception as exc:
                logger.warning("CircuitBreaker[%s] Redis STATUS failed: %s", self.service_name, exc)

        with self._lock:
            rem = max(0, int(round(self._mem_open_until - time.monotonic())))
            return {
                "service": self.service_name,
                "is_open": rem > 0,
                "open_seconds_remaining": rem,
                "failure_count": self._mem_failures,
                "backend": "memory",
            }


chatbot_cb = ServiceCircuitBreaker("chatbot", failure_threshold=3, open_seconds=30)
grader_cb = ServiceCircuitBreaker("ielts_grader", failure_threshold=3, open_seconds=30)
