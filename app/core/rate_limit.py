import time
import threading
import logging
from typing import Optional, Dict, Union
from uuid import UUID
from fastapi import Request, Depends, HTTPException
from app.core.redis import redis_manager
from app.core.exceptions import APIException
from app.core.metrics import record_rate_limit_rejected
from app.models.user import User, UserRole
from app.dependencies import get_current_user_optional

logger = logging.getLogger(__name__)

# Fallback in-memory cache if Redis is temporarily unreachable
_memory_lock = threading.Lock()
_memory_store: Dict[str, tuple[int, float]] = {}

# Atomic Redis fixed-window Lua script (eliminates GET -> INCR TOCTOU race condition)
_LUA_ATOMIC_FIXED_WINDOW = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local limit = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
if current >= limit then
    local rem = redis.call('TTL', KEYS[1])
    if rem < 0 then rem = ttl end
    return {0, current, rem}
end
local updated = redis.call('INCR', KEYS[1])
if updated == 1 then
    redis.call('EXPIRE', KEYS[1], ttl)
end
local rem = redis.call('TTL', KEYS[1])
if rem < 0 then rem = ttl end
return {1, updated, rem}
"""


class RateLimiter:
    """
    Reusable Rate Limiter for FastAPI endpoints.
    
    Supports:
    - User-based limits parameterized by UserRole
    - IP-based limits for public/unauthenticated routes
    - Redis-backed storage with automatic expiration
    - Graceful fallback to in-memory store if Redis is unavailable
    - Quota rollback mechanism when downstream operations fail
    
    Usage:
        # 1. As a dependency
        pronunciation_limiter = RateLimiter(
            resource="pronunciation_practice",
            role_limits={
                UserRole.GUEST_STUDENT: 10,
                UserRole.STUDENT: 50,
            },
            default_limit=50,
            period_seconds=86400,
        )
        
        @router.post("/practices", dependencies=[Depends(pronunciation_limiter)])
        async def create_practice(...):
            ...
            
        # 2. In error handling / rollback:
        except Exception:
            await pronunciation_limiter.rollback(current_user.id)
            raise
    """

    def __init__(
        self,
        resource: str,
        role_limits: Optional[Dict[Union[UserRole, str], int]] = None,
        default_limit: int = 50,
        period_seconds: int = 86400,
        by_ip: bool = False,
    ):
        self.resource = resource
        self.role_limits = role_limits or {}
        self.default_limit = default_limit
        self.period_seconds = period_seconds
        self.by_ip = by_ip

    def _get_limit_for_role(self, role: Optional[Union[UserRole, str]]) -> int:
        if role is None:
            return self.default_limit
        role_val = role.value if isinstance(role, UserRole) else str(role)
        for r, limit in self.role_limits.items():
            r_val = r.value if isinstance(r, UserRole) else str(r)
            if r_val == role_val:
                return limit
        return self.default_limit

    def get_cache_key(self, identifier: Union[str, UUID]) -> str:
        prefix = "ip" if self.by_ip else "user"
        return f"ratelimit:{self.resource}:{prefix}:{str(identifier)}"

    async def check_and_consume(
        self, identifier: Union[str, UUID], role: Optional[Union[UserRole, str]] = None
    ) -> dict:
        """
        Check and consume 1 quota unit.
        Raises APIException(429) if quota exceeded.
        Returns dict with usage info: {"used": int, "limit": int, "remaining": int}.
        """
        limit = self._get_limit_for_role(role)
        key = self.get_cache_key(identifier)

        client = redis_manager.redis_client
        role_str = role.value if isinstance(role, UserRole) else (str(role) if role else "ip")
        if client:
            try:
                eval_fn = getattr(client, "eval", None)
                if callable(eval_fn):
                    res = await eval_fn(
                        _LUA_ATOMIC_FIXED_WINDOW,
                        1,
                        key,
                        str(limit),
                        str(self.period_seconds),
                    )
                    allowed, used_val, retry_after = int(res[0]), int(res[1]), max(1, int(res[2]))
                    if not allowed:
                        record_rate_limit_rejected(self.resource, role_str)
                        raise APIException(
                            status_code=429,
                            code="RATE_LIMIT_EXCEEDED",
                            message=f"Đã đạt giới hạn {limit} lượt cho tính năng này. Vui lòng thử lại sau.",
                            details={
                                "limit": limit,
                                "used": used_val,
                                "remaining": 0,
                                "retry_after": retry_after,
                            },
                        )
                    return {
                        "key": key,
                        "used": used_val,
                        "limit": limit,
                        "remaining": max(0, limit - used_val),
                        "retry_after": retry_after,
                    }

                # Compatibility path for simple mock Redis clients without .eval()
                current_count = await client.get(key)
                count = int(current_count) if current_count else 0

                if count >= limit:
                    record_rate_limit_rejected(self.resource, role_str)
                    raise APIException(
                        status_code=429,
                        code="RATE_LIMIT_EXCEEDED",
                        message=f"Đã đạt giới hạn {limit} lượt/ngày cho tính năng này. Vui lòng thử lại sau.",
                        details={
                            "limit": limit,
                            "used": count,
                            "remaining": 0,
                            "retry_after": self.period_seconds,
                        },
                    )

                pipe = client.pipeline()
                pipe.incr(key)
                if not current_count:
                    pipe.expire(key, self.period_seconds)
                await pipe.execute()

                return {
                    "key": key,
                    "used": count + 1,
                    "limit": limit,
                    "remaining": max(0, limit - (count + 1)),
                }
            except APIException:
                raise
            except Exception as e:
                logger.warning("Redis rate-limit error, falling back to memory: %s", e)

        # Thread-safe in-memory fallback
        now = time.time()
        with _memory_lock:
            expired_keys = [k for k, (_, exp) in _memory_store.items() if exp <= now]
            for k in expired_keys:
                _memory_store.pop(k, None)

            count, expire_at = _memory_store.get(key, (0, now + self.period_seconds))
            if count >= limit and expire_at > now:
                retry_after = max(1, int(expire_at - now))
                record_rate_limit_rejected(self.resource, role_str)
                raise APIException(
                    status_code=429,
                    code="RATE_LIMIT_EXCEEDED",
                    message=f"Đã đạt giới hạn {limit} lượt cho tính năng này. Vui lòng thử lại sau.",
                    details={
                        "limit": limit,
                        "used": count,
                        "remaining": 0,
                        "retry_after": retry_after,
                    },
                )

            new_count = count + 1
            _memory_store[key] = (new_count, expire_at)
            return {
                "key": key,
                "used": new_count,
                "limit": limit,
                "remaining": max(0, limit - new_count),
                "retry_after": max(1, int(expire_at - now)),
            }

    async def try_consume(
        self, identifier: Union[str, UUID], role: Optional[Union[UserRole, str]] = None
    ) -> tuple[bool, dict]:
        """
        Kiểm tra & tiêu thụ 1 đơn vị quota mà không ném HTTP 429 khi vượt ngưỡng.
        Dùng cho Agent RPM limiter để tự động hạ cấp mượt sang chế độ RAG.
        """
        try:
            info = await self.check_and_consume(identifier=identifier, role=role)
            return True, info
        except APIException as exc:
            if exc.status_code == 429:
                return False, exc.details or {}
            raise

    async def rollback(self, identifier: Union[str, UUID]) -> None:
        """Rollback 1 quota unit in case of downstream failures."""
        key = self.get_cache_key(identifier)
        client = redis_manager.redis_client
        if client:
            try:
                await client.decr(key)
                return
            except Exception as e:
                logger.warning(f"Redis rate-limit rollback error: {e}")

        with _memory_lock:
            if key in _memory_store:
                count, exp = _memory_store[key]
                if count > 0:
                    _memory_store[key] = (count - 1, exp)

    def _read_memory_usage(self, key: str) -> tuple[int, Optional[int]]:
        """Clean expired in-memory keys and return (count, reset_in_seconds)."""
        now = time.time()
        with _memory_lock:
            expired_keys = [k for k, (_, exp) in _memory_store.items() if exp <= now]
            for k in expired_keys:
                _memory_store.pop(k, None)

            if key in _memory_store:
                count, expire_at = _memory_store[key]
                if count > 0 and expire_at > now:
                    return count, max(1, int(expire_at - now))
            return 0, None

    async def get_usage(
        self, identifier: Union[str, UUID], role: Optional[Union[UserRole, str]] = None
    ) -> dict:
        """Inspect current usage without consuming quota."""
        limit = self._get_limit_for_role(role)
        key = self.get_cache_key(identifier)
        client = redis_manager.redis_client
        count = 0
        reset_in_seconds: Optional[int] = None

        if client:
            try:
                current_count = await client.get(key)
                count = int(current_count) if current_count else 0
                if count > 0:
                    ttl = await client.ttl(key)
                    reset_in_seconds = ttl if ttl and ttl > 0 else self.period_seconds
                return {
                    "used": count,
                    "limit": limit,
                    "remaining": max(0, limit - count),
                    "reset_in_seconds": reset_in_seconds,
                }
            except Exception as e:
                logger.warning(f"Redis rate-limit inspect error: {e}")

        count, reset_in_seconds = self._read_memory_usage(key)
        return {
            "used": count,
            "limit": limit,
            "remaining": max(0, limit - count),
            "reset_in_seconds": reset_in_seconds,
        }

    async def __call__(
        self,
        request: Request,
        current_user: Optional[User] = Depends(get_current_user_optional),
    ) -> dict:
        """FastAPI Dependency callable."""
        if self.by_ip:
            forwarded = request.headers.get("X-Forwarded-For")
            ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "unknown")
            identifier = ip
            role = None
        else:
            if current_user is None:
                raise HTTPException(status_code=401, detail="Not authenticated")
            identifier = current_user.id
            role = current_user.role

        quota_info = await self.check_and_consume(identifier=identifier, role=role)
        request.state.rate_limit_info = quota_info
        return quota_info


api_burst_ip_limiter = RateLimiter(
    resource="api_burst",
    default_limit=60,
    period_seconds=60,
    by_ip=True,
)

public_lead_ip_limiter = RateLimiter(
    resource="public_lead",
    default_limit=10,
    period_seconds=60,
    by_ip=True,
)

auth_otp_ip_limiter = RateLimiter(
    resource="auth_otp",
    default_limit=5,
    period_seconds=60,
    by_ip=True,
)

public_chatbot_ip_limiter = RateLimiter(
    resource="chatbot_ask",
    default_limit=5,
    period_seconds=86400,
    by_ip=True,
)

chatbot_user_limiter = RateLimiter(
    resource="chatbot_ask",
    role_limits={
        UserRole.GUEST: 10,
        UserRole.GUEST_STUDENT: 10,
        UserRole.STUDENT: 50,
        UserRole.TEACHER: 100,
        UserRole.TA: 100,
        UserRole.OFFICE_ADMIN: 300,
        UserRole.CENTER_ADMIN: 300,
        UserRole.SYSTEM_ADMIN: 300,
    },
    default_limit=50,
    period_seconds=86400,
    by_ip=False,
)

# Backwards-compatible alias for existing imports and tests
guest_chatbot_user_limiter = chatbot_user_limiter

guest_ai_grader_ip_limiter = RateLimiter(
    resource="ai_grader_guest",
    default_limit=10,
    period_seconds=86400,
    by_ip=True,
)

ai_grader_user_limiter = RateLimiter(
    resource="ai_grader",
    role_limits={
        UserRole.GUEST: 10,
        UserRole.GUEST_STUDENT: 10,
        UserRole.STUDENT: 20,
        UserRole.TEACHER: 50,
        UserRole.TA: 50,
        UserRole.OFFICE_ADMIN: 100,
        UserRole.CENTER_ADMIN: 100,
        UserRole.SYSTEM_ADMIN: 100,
    },
    default_limit=20,
    period_seconds=86400,
    by_ip=False,
)

exam_ai_import_limiter = RateLimiter(
    resource="exam_ai_import",
    role_limits={
        UserRole.TEACHER: 25,
        UserRole.TA: 25,
        UserRole.CENTER_ADMIN: 100,
        UserRole.SYSTEM_ADMIN: 100,
    },
    default_limit=20,
    period_seconds=86400,
    by_ip=False,
)

exam_ai_helper_limiter = RateLimiter(
    resource="exam_ai_helper",
    role_limits={
        UserRole.GUEST: 10,
        UserRole.GUEST_STUDENT: 10,
        UserRole.STUDENT: 40,
        UserRole.TEACHER: 150,
        UserRole.TA: 150,
        UserRole.CENTER_ADMIN: 300,
        UserRole.SYSTEM_ADMIN: 300,
    },
    default_limit=40,
    period_seconds=86400,
    by_ip=False,
)

flashcard_ai_generate_limiter = RateLimiter(
    resource="flashcard_ai_generate",
    role_limits={
        UserRole.GUEST: 3,
        UserRole.GUEST_STUDENT: 3,
        UserRole.STUDENT: 20,
        UserRole.TEACHER: 50,
        UserRole.TA: 50,
        UserRole.OFFICE_ADMIN: 100,
        UserRole.CENTER_ADMIN: 100,
        UserRole.SYSTEM_ADMIN: 100,
    },
    default_limit=20,
    period_seconds=86400,
    by_ip=False,
)

flashcard_ai_quiz_limiter = RateLimiter(
    resource="flashcard_ai_quiz",
    role_limits={
        UserRole.GUEST: 3,
        UserRole.GUEST_STUDENT: 3,
        UserRole.STUDENT: 20,
        UserRole.TEACHER: 50,
        UserRole.TA: 50,
        UserRole.OFFICE_ADMIN: 100,
        UserRole.CENTER_ADMIN: 100,
        UserRole.SYSTEM_ADMIN: 100,
    },
    default_limit=20,
    period_seconds=86400,
    by_ip=False,
)

flashcard_ai_insight_limiter = RateLimiter(
    resource="flashcard_ai_insight",
    role_limits={
        UserRole.GUEST: 5,
        UserRole.GUEST_STUDENT: 5,
        UserRole.STUDENT: 30,
        UserRole.TEACHER: 50,
        UserRole.TA: 50,
        UserRole.OFFICE_ADMIN: 100,
        UserRole.CENTER_ADMIN: 100,
        UserRole.SYSTEM_ADMIN: 100,
    },
    default_limit=30,
    period_seconds=86400,
    by_ip=False,
)

flashcard_review_guest_limiter = RateLimiter(
    resource="flashcard_review",
    role_limits={
        UserRole.GUEST: 30,
        UserRole.GUEST_STUDENT: 30,
    },
    default_limit=30,
    period_seconds=86400,
    by_ip=False,
)

FLASHCARD_MAX_DECKS_BY_ROLE: Dict[UserRole, int] = {
    UserRole.GUEST: 2,
    UserRole.GUEST_STUDENT: 2,
    UserRole.STUDENT: 50,
    UserRole.TEACHER: 100,
    UserRole.TA: 100,
    UserRole.OFFICE_ADMIN: 200,
    UserRole.CENTER_ADMIN: 200,
    UserRole.SYSTEM_ADMIN: 200,
}

ADAPTIVE_QUIZ_DAILY_LIMIT_BY_ROLE: Dict[UserRole, int] = {
    UserRole.GUEST: 3,
    UserRole.GUEST_STUDENT: 3,
    UserRole.STUDENT: 10,
    UserRole.TEACHER: 20,
    UserRole.TA: 20,
    UserRole.OFFICE_ADMIN: 50,
    UserRole.CENTER_ADMIN: 50,
    UserRole.SYSTEM_ADMIN: 50,
}

public_agent_ip_rpm_limiter = RateLimiter(
    resource="chatbot_agent_rpm",
    default_limit=5,
    period_seconds=60,
    by_ip=True,
)

agent_user_rpm_limiter = RateLimiter(
    resource="chatbot_agent_rpm",
    role_limits={
        UserRole.GUEST: 5,
        UserRole.GUEST_STUDENT: 8,
        UserRole.STUDENT: 10,
        UserRole.TEACHER: 15,
        UserRole.TA: 15,
        UserRole.OFFICE_ADMIN: 20,
        UserRole.CENTER_ADMIN: 20,
        UserRole.SYSTEM_ADMIN: 20,
    },
    default_limit=10,
    period_seconds=60,
    by_ip=False,
)
