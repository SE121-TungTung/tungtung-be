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
        if not isinstance(keys, list):
            logger.warning("Supabase JWKS response from %s did not contain a keys list", jwks_url)
            raise APIException(
                status_code=401,
                code="INVALID_OAUTH_TOKEN",
                message="Không thể xác thực phiên đăng nhập Google.",
            )

        if not keys:
            logger.info("Supabase JWKS from %s returned an empty key set", jwks_url)
            self.clear()
            return []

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


def _get_supabase_apikey() -> str:
    return (
        (settings.SUPABASE_SERVICE_ROLE_KEY or "").strip()
        or (settings.SUPABASE_PUBLISHABLE_KEY or "").strip()
        or (settings.SUPABASE_ANON_KEY or "").strip()
    )


async def _verify_via_gotrue_user_endpoint(token: str) -> Dict[str, Any]:
    """Verify a Supabase access token against GoTrue GET /auth/v1/user."""
    base_url = (settings.SUPABASE_URL or "").strip().rstrip("/")
    apikey = _get_supabase_apikey()
    if not base_url or not apikey:
        logger.warning(
            "Supabase OAuth rejected: GoTrue /auth/v1/user fallback requires SUPABASE_URL and "
            "an API key (SUPABASE_SERVICE_ROLE_KEY, SUPABASE_PUBLISHABLE_KEY, or SUPABASE_ANON_KEY)."
        )
        raise _invalid_oauth_token()

    user_url = f"{base_url}/auth/v1/user"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                user_url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "apikey": apikey,
                },
            )
    except Exception as exc:
        logger.error("Failed to verify Supabase token via GoTrue %s: %s", user_url, exc)
        raise _invalid_oauth_token("Không thể xác thực phiên đăng nhập Google.") from exc

    if response.status_code != 200:
        logger.warning(
            "Supabase GoTrue /auth/v1/user rejected access token with HTTP %s",
            response.status_code,
        )
        raise _invalid_oauth_token()

    try:
        payload = response.json()
    except Exception as exc:
        logger.warning("Supabase GoTrue /auth/v1/user returned invalid JSON: %s", exc)
        raise _invalid_oauth_token() from exc

    if not isinstance(payload, dict):
        logger.warning("Supabase GoTrue /auth/v1/user returned non-object payload")
        raise _invalid_oauth_token()

    aud = payload.get("aud")
    if aud is not None and aud != "authenticated":
        logger.warning("Supabase GoTrue /auth/v1/user returned unexpected aud=%r", aud)
        raise _invalid_oauth_token()

    app_metadata = payload.get("app_metadata")
    if not isinstance(app_metadata, dict):
        app_metadata = {}

    user_metadata = payload.get("user_metadata")
    if not isinstance(user_metadata, dict):
        user_metadata = {}

    raw_email_verified = user_metadata.get("email_verified")
    if raw_email_verified is None:
        raw_email_verified = app_metadata.get("email_verified")
    if raw_email_verified is None and (
        payload.get("email_confirmed_at") or payload.get("confirmed_at")
    ):
        raw_email_verified = True

    return {
        "sub": payload.get("id") or payload.get("sub"),
        "email": payload.get("email"),
        "email_verified": raw_email_verified,
        "app_metadata": app_metadata,
        "user_metadata": user_metadata,
    }


async def _decode_asymmetric_token(token: str, alg: str, kid: Optional[str]) -> Optional[Dict[str, Any]]:
    base_url = (settings.SUPABASE_URL or "").strip().rstrip("/")
    if not base_url:
        logger.warning("Supabase OAuth rejected: SUPABASE_URL is not configured for %s verification", alg)
        raise _invalid_oauth_token()

    jwks_url = f"{base_url}/auth/v1/.well-known/jwks.json"
    expected_issuer = f"{base_url}/auth/v1"

    keys = await _jwks_cache.get_keys(jwks_url, force_refresh=False)
    if not keys:
        return None

    key_dict = _select_jwk(keys, kid)
    if key_dict is None and kid:
        keys = await _jwks_cache.get_keys(jwks_url, force_refresh=True)
        if not keys:
            return None
        key_dict = _select_jwk(keys, kid)

    if key_dict is None:
        logger.warning("Supabase OAuth rejected: no matching JWK found for kid=%r", kid)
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
        logger.warning("Supabase %s JWT verification failed: %s", alg, exc)
        raise _invalid_oauth_token() from exc


def _decode_symmetric_token(token: str) -> Dict[str, Any]:
    secret = (settings.SUPABASE_JWT_SECRET or "").strip()
    if not secret:
        logger.warning("Supabase OAuth rejected: SUPABASE_JWT_SECRET is not configured")
        raise _invalid_oauth_token()

    decode_kwargs: Dict[str, Any] = {
        "algorithms": ["HS256"],
        "audience": "authenticated",
    }
    base_url = (settings.SUPABASE_URL or "").strip().rstrip("/")
    if base_url:
        decode_kwargs["issuer"] = f"{base_url}/auth/v1"

    try:
        return jwt.decode(token, secret, **decode_kwargs)
    except JWTError as exc:
        logger.warning("Supabase HS256 JWT verification failed: %s", exc)
        raise _invalid_oauth_token() from exc


def _extract_allowed_provider(app_metadata: Dict[str, Any]) -> str:
    raw_provider = str(app_metadata.get("provider") or "").strip().lower()
    if raw_provider in ALLOWED_OAUTH_PROVIDERS:
        return raw_provider

    raw_providers = app_metadata.get("providers")
    if isinstance(raw_providers, list):
        for candidate in raw_providers:
            normalized = str(candidate or "").strip().lower()
            if normalized in ALLOWED_OAUTH_PROVIDERS:
                return normalized
    return ""


async def verify_supabase_access_token(token: str) -> SupabaseClaims:
    """Verify a Supabase JWT access token and return validated OAuth claims."""
    if not isinstance(token, str) or not token.strip():
        logger.warning("Supabase OAuth rejected: empty or non-string access token")
        raise _invalid_oauth_token()

    try:
        header = jwt.get_unverified_header(token)
    except JWTError as exc:
        logger.warning("Supabase OAuth rejected: malformed JWT header (%s)", exc)
        raise _invalid_oauth_token() from exc

    alg = header.get("alg")
    kid = header.get("kid")

    if alg in ("RS256", "ES256"):
        claims = await _decode_asymmetric_token(token, alg=alg, kid=kid)
        if claims is None:
            logger.info(
                "Supabase JWKS is empty for alg=%s; falling back to GoTrue /auth/v1/user",
                alg,
            )
            claims = await _verify_via_gotrue_user_endpoint(token)
    elif alg == "HS256":
        if (settings.SUPABASE_JWT_SECRET or "").strip():
            claims = _decode_symmetric_token(token)
        else:
            logger.info(
                "SUPABASE_JWT_SECRET is unset for HS256 token; falling back to GoTrue /auth/v1/user"
            )
            claims = await _verify_via_gotrue_user_endpoint(token)
    else:
        logger.warning("Supabase OAuth rejected: unsupported JWT alg=%r", alg)
        raise _invalid_oauth_token()

    sub = str(claims.get("sub") or "").strip()
    email_raw = claims.get("email")
    email = str(email_raw).strip().lower() if isinstance(email_raw, str) else ""
    if not sub or not email:
        logger.warning("Supabase OAuth rejected: verified token missing sub or email claim")
        raise _invalid_oauth_token()

    app_metadata = claims.get("app_metadata")
    if not isinstance(app_metadata, dict):
        app_metadata = {}

    user_metadata = claims.get("user_metadata")
    if not isinstance(user_metadata, dict):
        user_metadata = {}

    provider = _extract_allowed_provider(app_metadata)
    if provider not in ALLOWED_OAUTH_PROVIDERS:
        logger.warning(
            "Supabase OAuth rejected: unsupported provider=%r providers=%r",
            app_metadata.get("provider"),
            app_metadata.get("providers"),
        )
        raise APIException(
            status_code=403,
            code="UNSUPPORTED_OAUTH_PROVIDER",
            message="Hiện tại hệ thống chỉ hỗ trợ đăng nhập qua Google.",
        )

    raw_email_verified = claims.get("email_verified")
    if raw_email_verified is None:
        raw_email_verified = app_metadata.get("email_verified")
    if raw_email_verified is None:
        raw_email_verified = user_metadata.get("email_verified")

    if raw_email_verified is False:
        logger.warning("Supabase OAuth rejected: email_verified is False for sub=%s", sub)
        raise APIException(
            status_code=403,
            code="EMAIL_NOT_VERIFIED",
            message="Email Google của bạn chưa được xác minh.",
        )
    if provider != "google" and raw_email_verified is not True:
        logger.warning("Supabase OAuth rejected: email not verified for provider=%s", provider)
        raise APIException(
            status_code=403,
            code="EMAIL_NOT_VERIFIED",
            message="Email của bạn chưa được xác minh.",
        )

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
