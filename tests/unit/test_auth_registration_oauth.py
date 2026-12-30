from datetime import datetime, timedelta, timezone
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from jose import jwt
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from app.core.email_validators import (
    normalize_and_validate_email,
    validate_optional_vn_phone,
    validate_password_policy,
)
from app.core.exceptions import APIException
from app.core.otp_store import RegistrationOTPStore
from app.core.security import (
    create_password_reset_token,
    verify_password,
    verify_password_reset_token,
)
from app.core.supabase_auth import _jwks_cache, verify_supabase_access_token
from app.models.class_post import ClassPost, ClassPostType
from app.models.finance import Payment, PaymentGateway
from app.models.lead import Lead
from app.models.pronunciation import PronunciationPractice, TargetType
from app.models.user import PasswordResetOTP, User, UserRole, UserStatus
from app.repositories.user import user_repository
from app.routers import auth as auth_router
from app.schemas.system.token import RegisterOtpRequest, RegisterRequest
from app.schemas.system.user import UserBase, UserPasswordUpdate
from app.services.system.user_service import user_service


TEST_SUPABASE_URL = "https://test-project.supabase.co"
TEST_SUPABASE_ISSUER = f"{TEST_SUPABASE_URL}/auth/v1"


def _make_hs256_supabase_token(
    secret: str,
    *,
    sub: str = "supa-uid-123",
    email: str = "oauth.user@example.com",
    provider: str = "google",
    providers: list[str] | None = None,
    email_verified: bool | None = True,
    user_metadata_email_verified: bool | None = None,
    full_name: str = "Nguyen Google",
    avatar_url: str = "https://cdn.example.com/avatar.png",
    iss: str | None = TEST_SUPABASE_ISSUER,
) -> str:
    app_metadata: dict = {}
    if provider is not None:
        app_metadata["provider"] = provider
    if providers is not None:
        app_metadata["providers"] = providers

    user_metadata: dict = {
        "full_name": full_name,
        "avatar_url": avatar_url,
    }
    if user_metadata_email_verified is not None:
        user_metadata["email_verified"] = user_metadata_email_verified

    payload: dict = {
        "sub": sub,
        "aud": "authenticated",
        "exp": int(time.time()) + 300,
        "email": email,
        "app_metadata": app_metadata,
        "user_metadata": user_metadata,
    }
    if iss is not None:
        payload["iss"] = iss
    if email_verified is not None:
        payload["email_verified"] = email_verified

    return jwt.encode(payload, secret, algorithm="HS256")


# ---------------------------------------------------------------------------
# 1. Email & Password Validators + Schemas
# ---------------------------------------------------------------------------


def test_email_validation_allows_non_gmail_normalizes_and_rejects_disposable():
    assert normalize_and_validate_email("  Student.Name@Yahoo.COM ") == "student.name@yahoo.com"
    assert normalize_and_validate_email("Alice@University.Edu.VN") == "alice@university.edu.vn"
    assert normalize_and_validate_email("dev@outlook.com") == "dev@outlook.com"

    for disposable in ("temp@mailinator.com", "spam@yopmail.com", "x@tempmail.com"):
        with pytest.raises(ValueError):
            normalize_and_validate_email(disposable)

    for invalid in ("", "   ", "not-an-email", "missing@tld"):
        with pytest.raises(ValueError):
            normalize_and_validate_email(invalid)


def test_password_policy_and_register_schemas():
    assert validate_password_policy("StrongPass1") == "StrongPass1"

    invalid_passwords = [
        "",
        " LeadingSpace1",
        "TrailingSpace1 ",
        "Short1A",          # < 8 chars
        "A" * 129 + "a1",   # > 128 chars
        "lowercase123",     # missing uppercase
        "UPPERCASE123",     # missing lowercase
        "NoDigitsHere",     # missing digit
    ]
    for pwd in invalid_passwords:
        with pytest.raises(ValueError):
            validate_password_policy(pwd)

    assert validate_optional_vn_phone(None) is None
    assert validate_optional_vn_phone("   ") is None
    assert validate_optional_vn_phone("0912345678") == "0912345678"
    with pytest.raises(ValueError):
        validate_optional_vn_phone("84912345678")

    otp_req = RegisterOtpRequest(email="  User@Outlook.com ", full_name="  Nguyen   Van A  ")
    assert otp_req.email == "user@outlook.com"
    assert otp_req.full_name == "Nguyen Van A"

    reg_req = RegisterRequest(
        full_name="Tran Thi B",
        email="  TranB@Yahoo.com ",
        password="ValidPass1",
        phone="",
        otp_code="",
        guest_session_id="  ",
    )
    assert reg_req.email == "tranb@yahoo.com"
    assert reg_req.phone is None
    assert reg_req.otp_code is None
    assert reg_req.guest_session_id is None

    with pytest.raises(ValidationError):
        RegisterRequest(
            full_name="Tran Thi B",
            email="bad@mailinator.com",
            password="ValidPass1",
        )


# ---------------------------------------------------------------------------
# 2. OTP Store Lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_registration_otp_store_lifecycle():
    store = RegistrationOTPStore(ttl_seconds=600, cooldown_seconds=60, max_attempts=5)
    fake_redis = SimpleNamespace(redis_client=None)

    with patch("app.core.otp_store.redis_manager", fake_redis):
        code = await store.issue_otp("Alice@Example.com")
        assert len(code) == 6
        assert code.isdigit()

        # Immediate resend blocked by 60s cooldown
        with pytest.raises(APIException) as cd_exc:
            await store.issue_otp("alice@example.com")
        assert cd_exc.value.status_code == 429
        assert cd_exc.value.code == "OTP_COOLDOWN"

        # 5 wrong attempts -> 6th attempt hits 429 OTP_MAX_ATTEMPTS
        for _ in range(5):
            with pytest.raises(APIException) as wrong_exc:
                await store.verify_and_consume("alice@example.com", "000000" if code != "000000" else "999999")
            assert wrong_exc.value.status_code == 400
            assert wrong_exc.value.code == "OTP_INVALID_OR_EXPIRED"

        with pytest.raises(APIException) as max_exc:
            await store.verify_and_consume("alice@example.com", code)
        assert max_exc.value.status_code == 429
        assert max_exc.value.code == "OTP_MAX_ATTEMPTS"

        # Fresh OTP succeeds and consumes OTP + clears cooldown
        store.clear_memory()
        fresh_code = await store.issue_otp("bob@example.com")
        assert await store.verify_and_consume("bob@example.com", fresh_code) is True

        # Re-using consumed OTP fails
        with pytest.raises(APIException) as used_exc:
            await store.verify_and_consume("bob@example.com", fresh_code)
        assert used_exc.value.status_code == 400
        assert used_exc.value.code == "OTP_INVALID_OR_EXPIRED"

        # Cooldown was cleared on consumption, so issuing again succeeds
        second_code = await store.issue_otp("bob@example.com")
        assert len(second_code) == 6


# ---------------------------------------------------------------------------
# 3. Registration OTP Request & Self-Registration Service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_registration_otp_modes_and_duplicate():
    db = MagicMock()

    with patch.object(user_service.repository, "get_by_email", return_value=SimpleNamespace(id=uuid4())):
        with pytest.raises(APIException) as dup_exc:
            await user_service.request_registration_otp(db, "taken@example.com", "Taken User")
    assert dup_exc.value.status_code == 409
    assert dup_exc.value.code == "EMAIL_ALREADY_REGISTERED"

    with (
        patch.object(user_service.repository, "get_by_email", return_value=None),
        patch("app.services.system.user_service.settings.EMAIL_VERIFICATION_MODE", "bypass"),
    ):
        bypass_res = await user_service.request_registration_otp(db, "new@example.com", "New User")
    assert bypass_res == {
        "sent": False,
        "sandbox_mode": False,
        "mode": "bypass",
        "expires_in_seconds": 0,
    }

    with (
        patch.object(user_service.repository, "get_by_email", return_value=None),
        patch("app.services.system.user_service.settings.EMAIL_VERIFICATION_MODE", "sandbox"),
        patch("app.services.system.user_service.registration_otp_store.issue_otp", new=AsyncMock(return_value="123456")),
        patch("app.services.system.user_service.email_service.send_registration_otp_email", new=AsyncMock(return_value=True)) as mock_send,
    ):
        sandbox_res = await user_service.request_registration_otp(db, "new@example.com", "New User")
    assert sandbox_res == {
        "sent": True,
        "sandbox_mode": True,
        "mode": "sandbox",
        "expires_in_seconds": 600,
    }
    mock_send.assert_awaited_once()


@pytest.mark.asyncio
async def test_register_guest_student_creates_user_lead_and_claims_attempts():
    db = MagicMock()
    created_user = SimpleNamespace(
        id=uuid4(),
        email="newbie@yahoo.com",
        role=UserRole.GUEST_STUDENT,
        status=UserStatus.ACTIVE,
        auth_provider="local",
        is_first_login=False,
        must_change_password=False,
    )
    captured_user_data = {}

    def fake_create_user(_db, user_data, default_class_id=None):
        captured_user_data.update(user_data)
        return created_user

    payload = RegisterRequest(
        full_name="Le Thi Hoa",
        email="Newbie@Yahoo.com",
        password="Password123",
        phone="0901234567",
        otp_code="654321",
        guest_session_id="guest-sess-abc",
    )

    with (
        patch.object(user_service.repository, "get_by_email", return_value=None),
        patch("app.services.system.user_service.settings.EMAIL_VERIFICATION_MODE", "enforce"),
        patch("app.services.system.user_service.registration_otp_store.verify_otp", new=AsyncMock(return_value=True)) as mock_verify,
        patch("app.services.system.user_service.registration_otp_store.consume_otp", new=AsyncMock()) as mock_consume,
        patch.object(user_service.repository, "create_user", side_effect=fake_create_user),
        patch.object(user_service, "claim_guest_attempts", return_value=2) as mock_claim,
    ):
        res = await user_service.register_guest_student(db, payload)

    assert res is created_user
    mock_verify.assert_awaited_once_with("newbie@yahoo.com", "654321")
    mock_consume.assert_awaited_once_with("newbie@yahoo.com")
    assert captured_user_data["email"] == "newbie@yahoo.com"
    assert captured_user_data["role"] == UserRole.GUEST_STUDENT
    assert captured_user_data["auth_provider"] == "local"
    assert captured_user_data["is_first_login"] is False
    assert captured_user_data["must_change_password"] is False
    db.add.assert_called_once()
    added_lead = db.add.call_args.args[0]
    assert isinstance(added_lead, Lead)
    assert added_lead.source == "self_register"
    assert added_lead.user_id == created_user.id
    mock_claim.assert_called_once_with(db, created_user.id, "guest-sess-abc", commit=False)
    db.commit.assert_called_once()
    db.refresh.assert_called_once_with(created_user)


@pytest.mark.asyncio
async def test_register_guest_student_duplicate_and_otp_modes():
    db = MagicMock()
    payload_no_otp = RegisterRequest(
        full_name="Le Thi Hoa",
        email="dup@example.com",
        password="Password123",
    )

    with patch.object(user_service.repository, "get_by_email", return_value=SimpleNamespace(id=uuid4())):
        with pytest.raises(APIException) as dup_exc:
            await user_service.register_guest_student(db, payload_no_otp)
    assert dup_exc.value.status_code == 409
    assert dup_exc.value.code == "EMAIL_ALREADY_REGISTERED"

    for mode in ("enforce", "sandbox"):
        with (
            patch.object(user_service.repository, "get_by_email", return_value=None),
            patch("app.services.system.user_service.settings.EMAIL_VERIFICATION_MODE", mode),
        ):
            with pytest.raises(APIException) as otp_exc:
                await user_service.register_guest_student(db, payload_no_otp)
        assert otp_exc.value.status_code == 400
        assert otp_exc.value.code == "OTP_REQUIRED"

    created_user = SimpleNamespace(
        id=uuid4(),
        email="bypass@example.com",
        role=UserRole.GUEST_STUDENT,
        status=UserStatus.ACTIVE,
        is_first_login=False,
        must_change_password=False,
    )
    payload_bypass = RegisterRequest(
        full_name="Bypass User",
        email="bypass@example.com",
        password="Password123",
        otp_code=None,
    )
    with (
        patch.object(user_service.repository, "get_by_email", return_value=None),
        patch("app.services.system.user_service.settings.EMAIL_VERIFICATION_MODE", "bypass"),
        patch("app.services.system.user_service.registration_otp_store.verify_otp", new=AsyncMock()) as mock_verify,
        patch("app.services.system.user_service.registration_otp_store.consume_otp", new=AsyncMock()) as mock_consume,
        patch.object(user_service.repository, "create_user", return_value=created_user),
        patch.object(user_service, "claim_guest_attempts", return_value=0),
    ):
        res = await user_service.register_guest_student(db, payload_bypass)
    assert res is created_user
    mock_verify.assert_not_awaited()
    mock_consume.assert_not_awaited()


# ---------------------------------------------------------------------------
# 4. Supabase Google OAuth + OAuth-only Login Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_authenticate_supabase_oauth_new_and_existing_users():
    secret = "test-supabase-jwt-secret-32-chars!"
    db = MagicMock()
    new_user_id = uuid4()
    created_user = SimpleNamespace(
        id=new_user_id,
        email="oauth.user@example.com",
        role=UserRole.GUEST_STUDENT,
        status=UserStatus.ACTIVE,
        password_hash=None,
        is_first_login=False,
        must_change_password=False,
    )
    captured_user_data = {}

    def fake_create_user(_db, user_data, default_class_id=None):
        captured_user_data.update(user_data)
        return created_user

    token = _make_hs256_supabase_token(secret, sub="supa-new-1", email="oauth.user@example.com")

    with (
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret),
        patch.object(user_service.repository, "get_by_supabase_uid", return_value=None),
        patch.object(user_service.repository, "get_by_email", return_value=None),
        patch.object(user_service.repository, "create_user", side_effect=fake_create_user),
        patch.object(user_service, "claim_guest_attempts", return_value=1) as mock_claim,
    ):
        res = await user_service.authenticate_supabase_oauth(
            db=db,
            supabase_access_token=token,
            guest_session_id="guest-oauth-1",
        )

    assert res is created_user
    assert captured_user_data["password_hash"] is None
    assert captured_user_data["role"] == UserRole.GUEST_STUDENT
    assert captured_user_data["auth_provider"] == "google"
    assert captured_user_data["supabase_uid"] == "supa-new-1"
    assert captured_user_data["is_first_login"] is False
    assert captured_user_data["must_change_password"] is False
    added_lead = db.add.call_args.args[0]
    assert isinstance(added_lead, Lead)
    assert added_lead.source == "oauth_supabase"
    assert added_lead.user_id == new_user_id
    mock_claim.assert_called_once_with(db, new_user_id, "guest-oauth-1", commit=False)

    # Existing STUDENT preserves STUDENT role and links supabase_uid
    db_existing = MagicMock()
    existing_student = SimpleNamespace(
        id=uuid4(),
        email="student@example.com",
        role=UserRole.STUDENT,
        status=UserStatus.ACTIVE,
        supabase_uid=None,
        last_login=None,
        failed_login_attempts=2,
    )
    existing_token = _make_hs256_supabase_token(secret, sub="supa-link-2", email="student@example.com")

    with (
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret),
        patch.object(user_service.repository, "get_by_supabase_uid", return_value=None),
        patch.object(user_service.repository, "get_by_email", return_value=existing_student),
        patch.object(user_service, "claim_guest_attempts", return_value=0),
    ):
        linked = await user_service.authenticate_supabase_oauth(db_existing, existing_token)

    assert linked is existing_student
    assert existing_student.role == UserRole.STUDENT
    assert existing_student.supabase_uid == "supa-link-2"
    assert existing_student.last_login is not None
    assert existing_student.failed_login_attempts == 0
    db_existing.add.assert_not_called()


@pytest.mark.asyncio
async def test_authenticate_supabase_oauth_rejects_inactive_non_google_and_unverified():
    secret = "test-supabase-jwt-secret-32-chars!"
    db = MagicMock()

    # Inactive account -> 401 ACCOUNT_INACTIVE
    inactive_user = SimpleNamespace(
        id=uuid4(),
        email="inactive@example.com",
        role=UserRole.STUDENT,
        status=UserStatus.INACTIVE,
        supabase_uid="supa-inactive",
    )
    valid_token = _make_hs256_supabase_token(secret, sub="supa-inactive", email="inactive@example.com")
    with (
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret),
        patch.object(user_service.repository, "get_by_supabase_uid", return_value=inactive_user),
    ):
        with pytest.raises(APIException) as inactive_exc:
            await user_service.authenticate_supabase_oauth(db, valid_token)
    assert inactive_exc.value.status_code == 401
    assert inactive_exc.value.code == "ACCOUNT_INACTIVE"

    # Non-Google provider -> 403 UNSUPPORTED_OAUTH_PROVIDER
    github_token = _make_hs256_supabase_token(secret, provider="github")
    with (
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret),
    ):
        with pytest.raises(APIException) as prov_exc:
            await verify_supabase_access_token(github_token)
    assert prov_exc.value.status_code == 403
    assert prov_exc.value.code == "UNSUPPORTED_OAUTH_PROVIDER"

    # Unverified email -> 403 EMAIL_NOT_VERIFIED
    unverified_token = _make_hs256_supabase_token(secret, email_verified=False)
    with (
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret),
    ):
        with pytest.raises(APIException) as unver_exc:
            await verify_supabase_access_token(unverified_token)
    assert unver_exc.value.status_code == 403
    assert unver_exc.value.code == "EMAIL_NOT_VERIFIED"


@pytest.mark.asyncio
async def test_authenticate_user_rejects_oauth_only_account():
    db = MagicMock()
    oauth_user = SimpleNamespace(
        id=uuid4(),
        email="google.only@example.com",
        password_hash=None,
        status=UserStatus.ACTIVE,
    )

    with patch.object(user_service.repository, "get_by_email", return_value=oauth_user):
        with pytest.raises(APIException) as exc_info:
            await user_service.authenticate_user(db, "google.only@example.com", "AnyPass123")

    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "OAUTH_ONLY_ACCOUNT"

    # Repository authenticate also safely returns None when password_hash is None
    with patch.object(user_repository, "get_by_email", return_value=oauth_user):
        assert user_repository.authenticate(db, "google.only@example.com", "AnyPass123") is None


def test_auth_router_removed_dual_hook_and_added_new_routes():
    paths = {route.path for route in auth_router.router.routes}
    assert "/auth/dual-hook" not in paths
    assert "/auth/register/request-otp" in paths
    assert "/auth/register" in paths
    assert "/auth/oauth/supabase" in paths


# ---------------------------------------------------------------------------
# 5. Supabase Auth Hardening: Issuer, GoTrue Fallback, Providers & Email Verified
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_supabase_hs256_enforces_issuer_and_supports_providers_array_and_user_metadata_verified():
    secret = "test-supabase-jwt-secret-32-chars!"

    # Wrong issuer rejected with 401
    wrong_iss_token = _make_hs256_supabase_token(
        secret, iss="https://other-project.supabase.co/auth/v1"
    )
    with (
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret),
    ):
        with pytest.raises(APIException) as exc:
            await verify_supabase_access_token(wrong_iss_token)
    assert exc.value.status_code == 401
    assert exc.value.code == "INVALID_OAUTH_TOKEN"

    # Missing issuer rejected when SUPABASE_URL is configured
    missing_iss_token = _make_hs256_supabase_token(secret, iss=None)
    with (
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret),
    ):
        with pytest.raises(APIException) as missing_exc:
            await verify_supabase_access_token(missing_iss_token)
    assert missing_exc.value.status_code == 401
    assert missing_exc.value.code == "INVALID_OAUTH_TOKEN"

    # app_metadata.providers array containing "google" succeeds even when provider="email"
    linked_google_token = _make_hs256_supabase_token(
        secret,
        provider="email",
        providers=["email", "google"],
        email_verified=None,
        user_metadata_email_verified=True,
    )
    with (
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret),
    ):
        claims = await verify_supabase_access_token(linked_google_token)
    assert claims.provider == "google"
    assert claims.email_verified is True

    # user_metadata.email_verified=False is rejected when top-level & app_metadata omit it
    unverified_user_meta_token = _make_hs256_supabase_token(
        secret,
        email_verified=None,
        user_metadata_email_verified=False,
    )
    with (
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret),
    ):
        with pytest.raises(APIException) as um_exc:
            await verify_supabase_access_token(unverified_user_meta_token)
    assert um_exc.value.status_code == 403
    assert um_exc.value.code == "EMAIL_NOT_VERIFIED"


@pytest.mark.asyncio
async def test_supabase_gotrue_fallback_when_jwt_secret_unset_or_jwks_empty(caplog):
    hs256_token = _make_hs256_supabase_token("any-secret")

    gotrue_ok_resp = MagicMock()
    gotrue_ok_resp.status_code = 200
    gotrue_ok_resp.json.return_value = {
        "id": "supa-gotrue-uid-1",
        "aud": "authenticated",
        "email": "GoogleUser@Example.com",
        "email_confirmed_at": "2026-12-01T00:00:00Z",
        "app_metadata": {"provider": "email", "providers": ["email", "google"]},
        "user_metadata": {
            "full_name": "Khoi",
            "picture": "https://lh3.googleusercontent.com/a/photo",
            "email_verified": True,
        },
    }

    mock_client = AsyncMock()
    mock_client.get.return_value = gotrue_ok_resp
    mock_client_cm = MagicMock()
    mock_client_cm.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client_cm.__aexit__ = AsyncMock(return_value=None)

    with (
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", ""),
        patch("app.core.supabase_auth.settings.SUPABASE_SERVICE_ROLE_KEY", "sb_secret_test_key"),
        patch("app.core.supabase_auth.httpx.AsyncClient", return_value=mock_client_cm),
    ):
        claims = await verify_supabase_access_token(hs256_token)

    assert claims.sub == "supa-gotrue-uid-1"
    assert claims.email == "googleuser@example.com"
    assert claims.provider == "google"
    assert claims.full_name == "Khoi"
    assert claims.avatar_url == "https://lh3.googleusercontent.com/a/photo"
    assert claims.email_verified is True
    mock_client.get.assert_awaited_once_with(
        f"{TEST_SUPABASE_URL}/auth/v1/user",
        headers={
            "Authorization": f"Bearer {hs256_token}",
            "apikey": "sb_secret_test_key",
        },
    )

    # Empty JWKS for RS256 also falls back to GoTrue /auth/v1/user
    _jwks_cache.clear()
    fake_rs256_header_token = "eyJhbGciOiJSUzI1NiIsImtpZCI6ImstMSJ9.eyJzdWIiOiJ4In0.sig"
    jwks_empty_resp = MagicMock()
    jwks_empty_resp.status_code = 200
    jwks_empty_resp.raise_for_status = MagicMock()
    jwks_empty_resp.json.return_value = {"keys": []}

    mock_client_rs = AsyncMock()
    mock_client_rs.get.side_effect = [jwks_empty_resp, gotrue_ok_resp]
    mock_client_rs_cm = MagicMock()
    mock_client_rs_cm.__aenter__ = AsyncMock(return_value=mock_client_rs)
    mock_client_rs_cm.__aexit__ = AsyncMock(return_value=None)

    with (
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_SERVICE_ROLE_KEY", "sb_secret_test_key"),
        patch("app.core.supabase_auth.httpx.AsyncClient", return_value=mock_client_rs_cm),
    ):
        rs_claims = await verify_supabase_access_token(fake_rs256_header_token)
    assert rs_claims.sub == "supa-gotrue-uid-1"

    # GoTrue 401 -> raises 401 INVALID_OAUTH_TOKEN and logs warning
    gotrue_401_resp = MagicMock()
    gotrue_401_resp.status_code = 401
    mock_client_fail = AsyncMock()
    mock_client_fail.get.return_value = gotrue_401_resp
    mock_client_fail_cm = MagicMock()
    mock_client_fail_cm.__aenter__ = AsyncMock(return_value=mock_client_fail)
    mock_client_fail_cm.__aexit__ = AsyncMock(return_value=None)

    with (
        caplog.at_level(logging.WARNING, logger="app.core.supabase_auth"),
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", ""),
        patch("app.core.supabase_auth.settings.SUPABASE_SERVICE_ROLE_KEY", "sb_secret_test_key"),
        patch("app.core.supabase_auth.httpx.AsyncClient", return_value=mock_client_fail_cm),
    ):
        with pytest.raises(APIException) as fail_exc:
            await verify_supabase_access_token(hs256_token)
    assert fail_exc.value.status_code == 401
    assert fail_exc.value.code == "INVALID_OAUTH_TOKEN"
    assert any("HTTP 401" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 6. Registration OTP Atomicity & Email Delivery Failure Rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_registration_otp_rolls_back_on_email_failure():
    store = RegistrationOTPStore(ttl_seconds=600, cooldown_seconds=60, max_attempts=5)
    fake_redis = SimpleNamespace(redis_client=None)
    db = MagicMock()

    with (
        patch("app.core.otp_store.redis_manager", fake_redis),
        patch("app.services.system.user_service.registration_otp_store", store),
        patch.object(user_service.repository, "get_by_email", return_value=None),
        patch("app.services.system.user_service.settings.EMAIL_VERIFICATION_MODE", "enforce"),
        patch(
            "app.services.system.user_service.email_service.send_registration_otp_email",
            new=AsyncMock(return_value=False),
        ),
    ):
        with pytest.raises(APIException) as exc:
            await user_service.request_registration_otp(db, "retry@example.com", "Retry User")
        assert exc.value.status_code == 503
        assert exc.value.code == "EMAIL_DELIVERY_FAILED"

        # OTP and 60s cooldown must have been rolled back, so immediate retry succeeds
        with patch(
            "app.services.system.user_service.email_service.send_registration_otp_email",
            new=AsyncMock(return_value=True),
        ):
            ok_res = await user_service.request_registration_otp(db, "retry@example.com", "Retry User")
        assert ok_res["sent"] is True


@pytest.mark.asyncio
async def test_register_guest_student_preserves_otp_when_db_commit_fails():
    store = RegistrationOTPStore(ttl_seconds=600, cooldown_seconds=60, max_attempts=5)
    fake_redis = SimpleNamespace(redis_client=None)
    db = MagicMock()
    db.commit.side_effect = RuntimeError("transient DB failure")

    created_user = SimpleNamespace(
        id=uuid4(),
        email="persist@example.com",
        role=UserRole.GUEST_STUDENT,
        status=UserStatus.ACTIVE,
    )

    with (
        patch("app.core.otp_store.redis_manager", fake_redis),
        patch("app.services.system.user_service.registration_otp_store", store),
        patch.object(user_service.repository, "get_by_email", return_value=None),
        patch("app.services.system.user_service.settings.EMAIL_VERIFICATION_MODE", "enforce"),
        patch.object(user_service.repository, "create_user", return_value=created_user),
        patch.object(user_service, "claim_guest_attempts", return_value=0),
    ):
        code = await store.issue_otp("persist@example.com")
        payload = RegisterRequest(
            full_name="SingleWordName",
            email="persist@example.com",
            password="Password123",
            otp_code=code,
        )

        with pytest.raises(RuntimeError, match="transient DB failure"):
            await user_service.register_guest_student(db, payload)

        # OTP must still be valid for retry!
        db.commit.side_effect = None
        user = await user_service.register_guest_student(db, payload)
        assert user is created_user

        # After commit succeeds, OTP is now consumed and cannot be reused
        with pytest.raises(APIException) as reused_exc:
            await store.verify_otp("persist@example.com", code)
        assert reused_exc.value.status_code == 400
        assert reused_exc.value.code == "OTP_INVALID_OR_EXPIRED"


# ---------------------------------------------------------------------------
# 7. Name Splitting, OAuth Concurrency, and OAuth-Only Change Password Guard
# ---------------------------------------------------------------------------


def test_split_full_name_always_returns_valid_non_empty_bounded_parts():
    cases = [
        ("Nguyen Van A", ("Van A", "Nguyen")),
        ("Khoi", ("Khoi", "-")),
        ("   ", ("User", "-")),
        ("", ("User", "-")),
        ("minhkhoi.dev", ("minhkhoi.dev", "-")),
    ]
    for raw, expected in cases:
        fn, ln = user_service._split_full_name(raw)
        assert (fn, ln) == expected
        validated = UserBase(email="user@example.com", first_name=fn, last_name=ln)
        assert 1 <= len(validated.first_name) <= 100
        assert 1 <= len(validated.last_name) <= 100

    # Oversized names are bounded to <= 100 chars per part
    long_first = "A" * 150
    long_last = "B" * 150
    fn, ln = user_service._split_full_name(f"{long_last} {long_first}")
    assert len(fn) == 100
    assert len(ln) == 100
    UserBase(email="long@example.com", first_name=fn, last_name=ln)

    single_long_fn, single_long_ln = user_service._split_full_name("C" * 140)
    assert len(single_long_fn) == 100
    assert single_long_ln == "-"
    UserBase(email="singlelong@example.com", first_name=single_long_fn, last_name=single_long_ln)


@pytest.mark.asyncio
async def test_authenticate_supabase_oauth_handles_concurrent_integrity_error():
    secret = "test-supabase-jwt-secret-32-chars!"
    db = MagicMock()
    token = _make_hs256_supabase_token(
        secret,
        sub="supa-race-1",
        email="race@example.com",
        full_name="",  # forces single-word email prefix fallback
    )

    winner_user = SimpleNamespace(
        id=uuid4(),
        email="race@example.com",
        role=UserRole.GUEST_STUDENT,
        status=UserStatus.ACTIVE,
        supabase_uid=None,
        last_login=None,
        failed_login_attempts=1,
    )

    with (
        patch("app.core.supabase_auth.settings.SUPABASE_URL", TEST_SUPABASE_URL),
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret),
        patch.object(user_service.repository, "get_by_supabase_uid", side_effect=[None, None]),
        patch.object(user_service.repository, "get_by_email", side_effect=[None, winner_user]),
        patch.object(
            user_service.repository,
            "create_user",
            side_effect=IntegrityError("INSERT", {}, Exception("duplicate key")),
        ),
        patch.object(user_service, "claim_guest_attempts", return_value=1) as mock_claim,
    ):
        resolved = await user_service.authenticate_supabase_oauth(
            db=db,
            supabase_access_token=token,
            guest_session_id="guest-race-1",
        )

    assert resolved is winner_user
    assert winner_user.supabase_uid == "supa-race-1"
    assert winner_user.failed_login_attempts == 0
    db.rollback.assert_called_once()
    mock_claim.assert_called_once_with(db, winner_user.id, "guest-race-1", commit=False)
    db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_change_password_rejects_oauth_only_user_cleanly():
    db = MagicMock()
    oauth_user = SimpleNamespace(
        id=uuid4(),
        email="oauth.only@example.com",
        password_hash=None,
    )
    pwd_update = UserPasswordUpdate(current_password="OldPassword1", new_password="NewPassword1")

    assert verify_password("OldPassword1", None) is False

    with pytest.raises(APIException) as exc:
        await user_service.change_password(db, oauth_user, pwd_update)
    assert exc.value.status_code == 400
    assert exc.value.code == "OAUTH_ONLY_ACCOUNT"


# ---------------------------------------------------------------------------
# 8. Password Reset OTP Hardening (secrets, UTC, invalidation, used=True, email check)
# ---------------------------------------------------------------------------


def test_create_and_verify_password_reset_token_invalidates_prior_and_marks_used():
    db = MagicMock()
    update_mock = db.query.return_value.filter.return_value.update

    otp_code = create_password_reset_token("User@Example.com", db, commit=False)
    assert len(otp_code) == 6
    assert otp_code.isdigit()
    update_mock.assert_called_once_with({"used": True}, synchronize_session=False)
    db.add.assert_called_once()
    added_otp = db.add.call_args.args[0]
    assert isinstance(added_otp, PasswordResetOTP)
    assert added_otp.email == "user@example.com"
    assert added_otp.used is False
    assert added_otp.expires_at.tzinfo is timezone.utc
    assert added_otp.expires_at > datetime.now(timezone.utc)
    db.flush.assert_called_once()
    db.commit.assert_not_called()

    # Verify with mark_used=False leaves used=False; mark_used=True marks used=True
    valid_row = SimpleNamespace(
        email="user@example.com",
        otp_code=otp_code,
        used=False,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    db_verify = MagicMock()
    db_verify.query.return_value.filter.return_value.order_by.return_value.first.return_value = valid_row
    assert verify_password_reset_token(otp_code, db_verify) == "user@example.com"
    assert valid_row.used is False
    assert verify_password_reset_token(otp_code, db_verify, mark_used=True) == "user@example.com"
    assert valid_row.used is True

    # Expired OTP rejected
    expired_row = SimpleNamespace(
        email="user@example.com",
        otp_code="111111",
        used=False,
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=5),
    )
    db_verify.query.return_value.filter.return_value.order_by.return_value.first.return_value = expired_row
    assert verify_password_reset_token("111111", db_verify) is None


@pytest.mark.asyncio
async def test_request_and_reset_password_handles_email_failure_and_marks_otp_used():
    db = MagicMock()
    user = SimpleNamespace(
        id=uuid4(),
        email="reset@example.com",
        first_name="Reset",
        last_name="User",
        password_hash="old-hash",
        must_change_password=True,
        is_first_login=True,
        updated_at=None,
    )

    with (
        patch.object(user_service.repository, "get_by_email", return_value=user),
        patch("app.services.system.user_service.create_password_reset_token", return_value="654321") as mock_create,
        patch(
            "app.services.system.user_service.email_service.send_password_reset_email",
            new=AsyncMock(return_value=False),
        ),
    ):
        with pytest.raises(APIException) as exc:
            await user_service.request_password_reset(db, "reset@example.com")
    assert exc.value.status_code == 503
    assert exc.value.code == "EMAIL_DELIVERY_FAILED"
    mock_create.assert_called_once_with("reset@example.com", db, commit=False)
    db.rollback.assert_called_once()
    db.commit.assert_not_called()

    # Reset password calls verify_password_reset_token(..., mark_used=True)
    db_reset = MagicMock()
    with (
        patch("app.services.system.user_service.verify_password_reset_token", return_value="reset@example.com") as mock_verify,
        patch.object(user_service.repository, "get_by_email", return_value=user),
        patch("app.services.system.user_service.notification_service.send_notification", new=AsyncMock()),
    ):
        res = await user_service.reset_password(db_reset, "654321", "NewStrongPass1")
    assert res is user
    mock_verify.assert_called_once_with("654321", db_reset, mark_used=True)
    assert user.updated_at.tzinfo is timezone.utc
    db_reset.commit.assert_called_once()


# ---------------------------------------------------------------------------
# 9. Model Enum Column Length Regression Check
# ---------------------------------------------------------------------------


def test_enum_columns_accommodate_all_python_enum_values():
    checks = [
        (User.__table__.c.role, UserRole),
        (Payment.__table__.c.gateway, PaymentGateway),
        (ClassPost.__table__.c.post_type, ClassPostType),
        (PronunciationPractice.__table__.c.target_type, TargetType),
    ]
    for column, enum_cls in checks:
        assert column.type.length == 32
        for member in enum_cls:
            assert len(member.value) <= column.type.length


# ---------------------------------------------------------------------------
# 10. Redis-backed RegistrationOTPStore, JWKS Empty-Cache Clearing, EmailService
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_registration_otp_store_redis_lifecycle_and_ttl_expiry_race():
    class FakeAsyncRedis:
        def __init__(self):
            self.values: dict[str, str] = {}
            self.ttls: dict[str, int] = {}
            self.set_calls: list[tuple[str, str, int | None]] = []

        async def get(self, key: str):
            return self.values.get(key)

        async def set(self, key: str, value: str, ex: int | None = None):
            self.values[key] = value
            if ex is not None:
                self.ttls[key] = ex
            self.set_calls.append((key, value, ex))

        async def ttl(self, key: str) -> int:
            return self.ttls.get(key, -2)

        async def delete(self, key: str):
            self.values.pop(key, None)
            self.ttls.pop(key, None)

    redis_client = FakeAsyncRedis()
    fake_mgr = SimpleNamespace(redis_client=redis_client)
    store = RegistrationOTPStore(ttl_seconds=600, cooldown_seconds=60, max_attempts=3)

    with patch("app.core.otp_store.redis_manager", fake_mgr):
        code = await store.issue_otp("RedisUser@Example.com")
        otp_key = "reg_otp:code:redisuser@example.com"
        cd_key = "reg_otp:cooldown:redisuser@example.com"
        assert otp_key in redis_client.values
        assert cd_key in redis_client.values

        # Cooldown enforced via Redis
        with pytest.raises(APIException) as cd_exc:
            await store.issue_otp("redisuser@example.com")
        assert cd_exc.value.status_code == 429
        assert cd_exc.value.code == "OTP_COOLDOWN"

        # verify_otp does NOT delete OTP or cooldown keys
        assert await store.verify_otp("redisuser@example.com", code) is True
        assert otp_key in redis_client.values
        assert cd_key in redis_client.values

        # Wrong code preserves remaining TTL instead of resetting to full 600s
        redis_client.ttls[otp_key] = 245
        wrong = "000000" if code != "000000" else "999999"
        with pytest.raises(APIException) as wrong_exc:
            await store.verify_otp("redisuser@example.com", wrong)
        assert wrong_exc.value.status_code == 400
        assert wrong_exc.value.code == "OTP_INVALID_OR_EXPIRED"
        assert redis_client.ttls[otp_key] == 245

        # Race: key expires between GET and TTL (ttl returns -2) -> must NOT resurrect key!
        redis_client.ttls.pop(otp_key, None)  # ttl() returns -2
        set_count_before = len(redis_client.set_calls)
        with pytest.raises(APIException) as race_exc:
            await store.verify_otp("redisuser@example.com", wrong)
        assert race_exc.value.status_code == 400
        assert len(redis_client.set_calls) == set_count_before

        # consume_otp deletes both keys
        await store.consume_otp("redisuser@example.com")
        assert otp_key not in redis_client.values
        assert cd_key not in redis_client.values

        # revoke_otp clears issued OTP + cooldown so immediate retry works
        code2 = await store.issue_otp("redisuser@example.com")
        assert len(code2) == 6
        await store.revoke_otp("redisuser@example.com")
        assert otp_key not in redis_client.values
        assert cd_key not in redis_client.values
        code3 = await store.issue_otp("redisuser@example.com")
        assert len(code3) == 6


@pytest.mark.asyncio
async def test_jwks_cache_clears_stale_keys_when_endpoint_returns_empty():
    _jwks_cache.clear()
    jwks_url = f"{TEST_SUPABASE_URL}/auth/v1/.well-known/jwks.json"

    resp_non_empty = MagicMock()
    resp_non_empty.raise_for_status = MagicMock()
    resp_non_empty.json.return_value = {"keys": [{"kid": "old-kid", "kty": "RSA"}]}

    resp_empty = MagicMock()
    resp_empty.raise_for_status = MagicMock()
    resp_empty.json.return_value = {"keys": []}

    mock_client = AsyncMock()
    mock_client.get.side_effect = [resp_non_empty, resp_empty]
    mock_client_cm = MagicMock()
    mock_client_cm.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client_cm.__aexit__ = AsyncMock(return_value=None)

    with patch("app.core.supabase_auth.httpx.AsyncClient", return_value=mock_client_cm):
        first = await _jwks_cache.get_keys(jwks_url, force_refresh=False)
        assert len(first) == 1
        assert _jwks_cache.is_valid(jwks_url) is True

        refreshed = await _jwks_cache.get_keys(jwks_url, force_refresh=True)
        assert refreshed == []
        assert _jwks_cache.is_valid(jwks_url) is False
        assert _jwks_cache.keys == []


@pytest.mark.asyncio
async def test_email_service_reads_mail_password_dynamically_and_rejects_empty():
    from app.services.infra.email_service import email_service

    with (
        patch("app.services.infra.email_service.settings.MAIL_PASSWORD", ""),
        patch("app.services.infra.email_service.httpx.AsyncClient") as mock_http,
    ):
        sent = await email_service.send_password_reset_email(
            email="user@example.com",
            username="User",
            reset_token="123456",
        )
    assert sent is False
    mock_http.assert_not_called()
