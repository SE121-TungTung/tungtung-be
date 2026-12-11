from dataclasses import dataclass
import logging
import time
from typing import Any, Dict, List, Optional

import httpx
from jose import JWTError, jwt

from app.core.config import settings
from app.core.exceptions import APIException

logger = logging.getLogger(__name__)

JWKS_CACHE_TTL_SECONDS = 3600
ALLOWED_OAUTH_PROVIDERS = {"google"}


@dataclass(frozen=True)
class SupabaseClaims:
    """Verified user identity claims extracted from a Supabase access token."""

    sub: str
    email: str
    provider: str
    full_name: str
    avatar_url: Optional[str]
    email_verified: bool


class _JWKSCache:
    def __init__(self, ttl_seconds: int = JWKS_CACHE_TTL_SECONDS):
        self.ttl_seconds = ttl_seconds
        self.keys: List[Dict[str, Any]] = []
        self.fetched_at: float = 0.0
        self.jwks_url: Optional[str] = None

    def clear(self) -> None:
        self.keys = []
        self.fetched_at = 0.0
        self.jwks_url = None

    def is_valid(self, jwks_url: str) -> bool:
        return (
            bool(self.keys)
            and self.jwks_url == jwks_url
            and (time.monotonic() - self.fetched_at) < self.ttl_seconds
        )

    async def get_keys(self, jwks_url: str, force_refresh: bool = False) -> List[Dict[str, Any]]:
        if not force_refresh and self.is_valid(jwks_url):
            return self.keys

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(jwks_url)
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            logger.error("Failed to fetch Supabase JWKS from %s: %s", jwks_url, exc)
            raise APIException(
                status_code=401,
                code="INVALID_OAUTH_TOKEN",
                message="Không thể xác thực phiên đăng nhập Google.",
            ) from exc

        keys = payload.get("keys") if isinstance(payload, dict) else None
        if not isinstance(keys, list) or not keys:
            raise APIException(
                status_code=401,
                code="INVALID_OAUTH_TOKEN",
                message="Không thể xác thực phiên đăng nhập Google.",
            )

        self.keys = keys
        self.fetched_at = time.monotonic()
        self.jwks_url = jwks_url
        return self.keys


_jwks_cache = _JWKSCache()


def _select_jwk(keys: List[Dict[str, Any]], kid: Optional[str]) -> Optional[Dict[str, Any]]:
    if kid:
        for key in keys:
            if key.get("kid") == kid:
                return key
        return None
    if len(keys) == 1:
        return keys[0]
    return None


def _invalid_oauth_token(message: str = "Phiên đăng nhập Google không hợp lệ hoặc đã hết hạn.") -> APIException:
    return APIException(status_code=401, code="INVALID_OAUTH_TOKEN", message=message)


async def _decode_asymmetric_token(token: str, alg: str, kid: Optional[str]) -> Dict[str, Any]:
    if not settings.SUPABASE_URL:
        raise _invalid_oauth_token()

    base_url = settings.SUPABASE_URL.rstrip("/")
    jwks_url = f"{base_url}/auth/v1/.well-known/jwks.json"
    expected_issuer = f"{base_url}/auth/v1"

    keys = await _jwks_cache.get_keys(jwks_url, force_refresh=False)
    key_dict = _select_jwk(keys, kid)
    if key_dict is None and kid:
        keys = await _jwks_cache.get_keys(jwks_url, force_refresh=True)
        key_dict = _select_jwk(keys, kid)

    if key_dict is None:
        raise _invalid_oauth_token()

    try:
        return jwt.decode(
            token,
            key_dict,
            algorithms=[alg],
            audience="authenticated",
            issuer=expected_issuer,
        )
    except JWTError as exc:
        raise _invalid_oauth_token() from exc


def _decode_symmetric_token(token: str) -> Dict[str, Any]:
    if not settings.SUPABASE_JWT_SECRET:
        raise _invalid_oauth_token()
    try:
        return jwt.decode(
            token,
            settings.SUPABASE_JWT_SECRET,
            algorithms=["HS256"],
            audience="authenticated",
        )
    except JWTError as exc:
        raise _invalid_oauth_token() from exc


async def verify_supabase_access_token(token: str) -> SupabaseClaims:
    """Verify a Supabase JWT access token and return validated OAuth claims."""
    if not isinstance(token, str) or not token.strip():
        raise _invalid_oauth_token()

    try:
        header = jwt.get_unverified_header(token)
    except JWTError as exc:
        raise _invalid_oauth_token() from exc

    alg = header.get("alg")
    kid = header.get("kid")

    if alg in ("RS256", "ES256"):
        claims = await _decode_asymmetric_token(token, alg=alg, kid=kid)
    elif alg == "HS256":
        claims = _decode_symmetric_token(token)
    else:
        raise _invalid_oauth_token()

    sub = str(claims.get("sub") or "").strip()
    email_raw = claims.get("email")
    email = str(email_raw).strip().lower() if isinstance(email_raw, str) else ""
    if not sub or not email:
        raise _invalid_oauth_token()

    app_metadata = claims.get("app_metadata")
    if not isinstance(app_metadata, dict):
        app_metadata = {}

    provider = str(app_metadata.get("provider") or "").strip().lower()
    if provider not in ALLOWED_OAUTH_PROVIDERS:
        raise APIException(
            status_code=403,
            code="UNSUPPORTED_OAUTH_PROVIDER",
            message="Hiện tại hệ thống chỉ hỗ trợ đăng nhập qua Google.",
        )

    raw_email_verified = claims.get("email_verified")
    if raw_email_verified is None:
        raw_email_verified = app_metadata.get("email_verified")

    if raw_email_verified is False:
        raise APIException(
            status_code=403,
            code="EMAIL_NOT_VERIFIED",
            message="Email Google của bạn chưa được xác minh.",
        )
    if provider != "google" and raw_email_verified is not True:
        raise APIException(
            status_code=403,
            code="EMAIL_NOT_VERIFIED",
            message="Email của bạn chưa được xác minh.",
        )

    user_metadata = claims.get("user_metadata")
    if not isinstance(user_metadata, dict):
        user_metadata = {}

    full_name = str(
        user_metadata.get("full_name")
        or user_metadata.get("name")
        or ""
    ).strip()
    avatar_raw = user_metadata.get("avatar_url") or user_metadata.get("picture")
    avatar_url = str(avatar_raw).strip() if isinstance(avatar_raw, str) and avatar_raw.strip() else None

    return SupabaseClaims(
        sub=sub,
        email=email,
        provider=provider,
        full_name=full_name,
        avatar_url=avatar_url,
        email_verified=True if raw_email_verified is None else bool(raw_email_verified),
    )
