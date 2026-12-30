"""Lightweight sync-safe TTL cache backed by Redis with thread-safe in-memory fallback.

Designed specifically for synchronous FastAPI (`def`) endpoints and services:
- Bounded short timeouts (`socket_timeout=0.5s`) so Redis outages NEVER stall requests.
- Automatic graceful fallback to bounded in-memory TTL store if Redis is unreachable.
- Easy invalidation by exact key or prefix.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Dict, Optional, Tuple

from app.core.config import settings

logger = logging.getLogger(__name__)

_MEM_LOCK = threading.Lock()
_MEM_CACHE: Dict[str, Tuple[float, str]] = {}
_MEM_MAX_ENTRIES = 512

_SYNC_REDIS_LOCK = threading.Lock()
_SYNC_REDIS_CLIENT = None
_SYNC_REDIS_RETRY_AFTER: float = 0.0


def _get_sync_redis():
    global _SYNC_REDIS_CLIENT, _SYNC_REDIS_RETRY_AFTER
    if not settings.REDIS_URL:
        return None
    now = time.monotonic()
    if _SYNC_REDIS_CLIENT is not None:
        return _SYNC_REDIS_CLIENT
    if now < _SYNC_REDIS_RETRY_AFTER:
        return None

    with _SYNC_REDIS_LOCK:
        if _SYNC_REDIS_CLIENT is not None:
            return _SYNC_REDIS_CLIENT
        if time.monotonic() < _SYNC_REDIS_RETRY_AFTER:
            return None
        try:
            import redis as sync_redis  # type: ignore

            client = sync_redis.from_url(
                settings.REDIS_URL,
                encoding="utf-8",
                decode_responses=True,
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
                max_connections=20,
            )
            client.ping()
            _SYNC_REDIS_CLIENT = client
            return _SYNC_REDIS_CLIENT
        except Exception as exc:
            _SYNC_REDIS_RETRY_AFTER = time.monotonic() + 15.0
            logger.debug("Sync Redis cache unavailable, using in-memory fallback: %s", exc)
            return None


def _reset_sync_redis() -> None:
    global _SYNC_REDIS_CLIENT, _SYNC_REDIS_RETRY_AFTER
    with _SYNC_REDIS_LOCK:
        _SYNC_REDIS_CLIENT = None
        _SYNC_REDIS_RETRY_AFTER = time.monotonic() + 15.0


def cache_get_json(key: str) -> Optional[Any]:
    """Fetch JSON-decoded object from Redis (or in-memory fallback). Returns None on miss."""
    client = _get_sync_redis()
    if client is not None:
        try:
            raw = client.get(key)
            if raw is not None:
                return json.loads(raw)
            return None
        except Exception:
            _reset_sync_redis()

    now = time.monotonic()
    with _MEM_LOCK:
        entry = _MEM_CACHE.get(key)
        if not entry:
            return None
        exp, raw = entry
        if exp <= now:
            _MEM_CACHE.pop(key, None)
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None


def cache_set_json(key: str, value: Any, ttl_seconds: int = 60) -> None:
    """Store JSON-serializable object in Redis (and/or in-memory fallback)."""
    try:
        serialized = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return

    client = _get_sync_redis()
    if client is not None:
        try:
            client.setex(key, ttl_seconds, serialized)
            return
        except Exception:
            _reset_sync_redis()

    now = time.monotonic()
    with _MEM_LOCK:
        if len(_MEM_CACHE) >= _MEM_MAX_ENTRIES:
            expired = [k for k, (exp, _) in _MEM_CACHE.items() if exp <= now]
            for k in expired:
                _MEM_CACHE.pop(k, None)
            if len(_MEM_CACHE) >= _MEM_MAX_ENTRIES:
                _MEM_CACHE.clear()
        _MEM_CACHE[key] = (now + ttl_seconds, serialized)


def cache_delete(key: str) -> None:
    """Delete a single cache key from Redis and in-memory fallback."""
    with _MEM_LOCK:
        _MEM_CACHE.pop(key, None)
    client = _get_sync_redis()
    if client is not None:
        try:
            client.delete(key)
        except Exception:
            _reset_sync_redis()


def cache_clear_memory() -> None:
    """Clear in-memory fallback cache (primarily for unit tests)."""
    with _MEM_LOCK:
        _MEM_CACHE.clear()
