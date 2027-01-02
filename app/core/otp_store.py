import inspect
import json
import logging
import secrets
import time
from typing import Dict, Optional, Tuple

from app.core.exceptions import APIException
from app.core.redis import redis_manager

logger = logging.getLogger(__name__)

OTP_TTL_SECONDS = 600
OTP_COOLDOWN_SECONDS = 60
OTP_MAX_ATTEMPTS = 5


async def _maybe_await(result):
    if inspect.isawaitable(result):
        return await result
    return result


class RegistrationOTPStore:
    """Stores 6-digit registration OTPs in Redis with an in-memory fallback."""

    def __init__(
        self,
        ttl_seconds: int = OTP_TTL_SECONDS,
        cooldown_seconds: int = OTP_COOLDOWN_SECONDS,
        max_attempts: int = OTP_MAX_ATTEMPTS,
        key_prefix: str = "reg_otp",
    ):
        self.ttl_seconds = ttl_seconds
        self.cooldown_seconds = cooldown_seconds
        self.max_attempts = max_attempts
        self.key_prefix = key_prefix
        # In-memory fallback stores:
        # _memory_otps[email] = (otp_code, attempts, expires_at_monotonic)
        # _memory_cooldowns[email] = cooldown_expires_at_monotonic
        self._memory_otps: Dict[str, Tuple[str, int, float]] = {}
        self._memory_cooldowns: Dict[str, float] = {}

    @staticmethod
    def _normalize_email(email: str) -> str:
        return email.strip().lower()

    def _otp_key(self, email: str) -> str:
        return f"{self.key_prefix}:code:{email}"

    def _cooldown_key(self, email: str) -> str:
        return f"{self.key_prefix}:cooldown:{email}"

    def _prune_memory(self, now: float) -> None:
        expired_otps = [k for k, (_, _, exp) in self._memory_otps.items() if exp <= now]
        for k in expired_otps:
            self._memory_otps.pop(k, None)

        expired_cd = [k for k, exp in self._memory_cooldowns.items() if exp <= now]
        for k in expired_cd:
            self._memory_cooldowns.pop(k, None)

    @staticmethod
    def _decode_payload(raw_value) -> Optional[dict]:
        if raw_value is None:
            return None
        if isinstance(raw_value, bytes):
            raw_value = raw_value.decode("utf-8")
        if isinstance(raw_value, str):
            try:
                data = json.loads(raw_value)
                if isinstance(data, dict) and "code" in data:
                    return data
            except json.JSONDecodeError:
                return None
        return None

    async def issue_otp(self, email: str) -> str:
        """Generate and store a 6-digit OTP unless the email is within resend cooldown."""
        normalized = self._normalize_email(email)
        code = f"{secrets.randbelow(1_000_000):06d}"
        payload = json.dumps({"code": code, "attempts": 0})
        otp_key = self._otp_key(normalized)
        cooldown_key = self._cooldown_key(normalized)

        client = redis_manager.redis_client
        if client is not None:
            try:
                in_cooldown = await _maybe_await(client.get(cooldown_key))
                if in_cooldown:
                    raise APIException(
                        status_code=429,
                        code="OTP_COOLDOWN",
                        message="Vui lòng đợi 60 giây trước khi yêu cầu gửi lại mã OTP.",
                    )
                await _maybe_await(client.set(otp_key, payload, ex=self.ttl_seconds))
                await _maybe_await(client.set(cooldown_key, "1", ex=self.cooldown_seconds))
                return code
            except APIException:
                raise
            except Exception as exc:
                logger.warning("Redis OTP issue error, falling back to memory: %s", exc)

        now = time.monotonic()
        self._prune_memory(now)
        cooldown_exp = self._memory_cooldowns.get(normalized)
        if cooldown_exp and cooldown_exp > now:
            raise APIException(
                status_code=429,
                code="OTP_COOLDOWN",
                message="Vui lòng đợi 60 giây trước khi yêu cầu gửi lại mã OTP.",
            )

        self._memory_otps[normalized] = (code, 0, now + self.ttl_seconds)
        self._memory_cooldowns[normalized] = now + self.cooldown_seconds
        return code

    async def _delete_keys(self, email: str) -> None:
        normalized = self._normalize_email(email)
        otp_key = self._otp_key(normalized)
        cooldown_key = self._cooldown_key(normalized)

        client = redis_manager.redis_client
        if client is not None:
            try:
                await _maybe_await(client.delete(otp_key))
                await _maybe_await(client.delete(cooldown_key))
            except Exception as exc:
                logger.warning("Redis OTP delete error, clearing memory fallback: %s", exc)

        self._memory_otps.pop(normalized, None)
        self._memory_cooldowns.pop(normalized, None)

    async def consume_otp(self, email: str) -> None:
        """Delete an OTP and its resend cooldown after registration succeeds."""
        await self._delete_keys(email)

    async def revoke_otp(self, email: str) -> None:
        """Roll back an issued OTP and resend cooldown when delivery fails."""
        await self._delete_keys(email)

    async def verify_otp(self, email: str, otp_code: str) -> bool:
        """Verify OTP in constant time without consuming it."""
        normalized = self._normalize_email(email)
        candidate = (otp_code or "").strip()
        otp_key = self._otp_key(normalized)

        client = redis_manager.redis_client
        if client is not None:
            try:
                raw = await _maybe_await(client.get(otp_key))
                data = self._decode_payload(raw)
                if not data:
                    raise APIException(
                        status_code=400,
                        code="OTP_INVALID_OR_EXPIRED",
                        message="Mã OTP không hợp lệ hoặc đã hết hạn.",
                    )

                attempts = int(data.get("attempts", 0))
                if attempts >= self.max_attempts:
                    raise APIException(
                        status_code=429,
                        code="OTP_MAX_ATTEMPTS",
                        message="Bạn đã nhập sai mã OTP quá 5 lần. Vui lòng yêu cầu mã mới.",
                    )

                expected_code = str(data["code"])
                if not candidate or not secrets.compare_digest(candidate, expected_code):
                    data["attempts"] = attempts + 1
                    ttl_remaining = await _maybe_await(client.ttl(otp_key))
                    if ttl_remaining != -2:
                        ttl = (
                            int(ttl_remaining)
                            if isinstance(ttl_remaining, int) and ttl_remaining > 0
                            else self.ttl_seconds
                        )
                        await _maybe_await(client.set(otp_key, json.dumps(data), ex=ttl))
                    raise APIException(
                        status_code=400,
                        code="OTP_INVALID_OR_EXPIRED",
                        message="Mã OTP không hợp lệ hoặc đã hết hạn.",
                    )

                return True
            except APIException:
                raise
            except Exception as exc:
                logger.warning("Redis OTP verify error, falling back to memory: %s", exc)

        now = time.monotonic()
        self._prune_memory(now)
        record = self._memory_otps.get(normalized)
        if not record:
            raise APIException(
                status_code=400,
                code="OTP_INVALID_OR_EXPIRED",
                message="Mã OTP không hợp lệ hoặc đã hết hạn.",
            )

        expected_code, attempts, expires_at = record
        if expires_at <= now:
            self._memory_otps.pop(normalized, None)
            raise APIException(
                status_code=400,
                code="OTP_INVALID_OR_EXPIRED",
                message="Mã OTP không hợp lệ hoặc đã hết hạn.",
            )

        if attempts >= self.max_attempts:
            raise APIException(
                status_code=429,
                code="OTP_MAX_ATTEMPTS",
                message="Bạn đã nhập sai mã OTP quá 5 lần. Vui lòng yêu cầu mã mới.",
            )

        if not candidate or not secrets.compare_digest(candidate, expected_code):
            self._memory_otps[normalized] = (expected_code, attempts + 1, expires_at)
            raise APIException(
                status_code=400,
                code="OTP_INVALID_OR_EXPIRED",
                message="Mã OTP không hợp lệ hoặc đã hết hạn.",
            )

        return True

    async def verify_and_consume(self, email: str, otp_code: str) -> bool:
        """Verify OTP in constant time; delete OTP and cooldown on success."""
        await self.verify_otp(email, otp_code)
        await self.consume_otp(email)
        return True

    def clear_memory(self) -> None:
        """Clear in-memory OTP and cooldown state (useful for unit tests)."""
        self._memory_otps.clear()
        self._memory_cooldowns.clear()


registration_otp_store = RegistrationOTPStore()
password_setup_otp_store = RegistrationOTPStore(key_prefix="pwd_setup_otp")
