import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from jose import jwt
from pydantic import ValidationError

from app.core.email_validators import (
    normalize_and_validate_email,
    validate_optional_vn_phone,
    validate_password_policy,
)
from app.core.exceptions import APIException
from app.core.otp_store import RegistrationOTPStore
from app.core.supabase_auth import verify_supabase_access_token
from app.models.lead import Lead
from app.models.user import UserRole, UserStatus
from app.repositories.user import user_repository
from app.routers import auth as auth_router
from app.schemas.system.token import RegisterOtpRequest, RegisterRequest
from app.services.system.user_service import user_service


def _make_hs256_supabase_token(
    secret: str,
    *,
    sub: str = "supa-uid-123",
    email: str = "oauth.user@example.com",
    provider: str = "google",
    email_verified: bool = True,
    full_name: str = "Nguyen Google",
    avatar_url: str = "https://cdn.example.com/avatar.png",
) -> str:
    payload = {
        "sub": sub,
        "aud": "authenticated",
        "exp": int(time.time()) + 300,
        "email": email,
        "email_verified": email_verified,
        "app_metadata": {"provider": provider},
        "user_metadata": {
            "full_name": full_name,
            "avatar_url": avatar_url,
        },
    }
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
        patch("app.services.system.user_service.registration_otp_store.verify_and_consume", new=AsyncMock(return_value=True)) as mock_verify,
        patch.object(user_service.repository, "create_user", side_effect=fake_create_user),
        patch.object(user_service, "claim_guest_attempts", return_value=2) as mock_claim,
    ):
        res = await user_service.register_guest_student(db, payload)

    assert res is created_user
    mock_verify.assert_awaited_once_with("newbie@yahoo.com", "654321")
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
        patch("app.services.system.user_service.registration_otp_store.verify_and_consume", new=AsyncMock()) as mock_verify,
        patch.object(user_service.repository, "create_user", return_value=created_user),
        patch.object(user_service, "claim_guest_attempts", return_value=0),
    ):
        res = await user_service.register_guest_student(db, payload_bypass)
    assert res is created_user
    mock_verify.assert_not_awaited()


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
        patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret),
        patch.object(user_service.repository, "get_by_supabase_uid", return_value=inactive_user),
    ):
        with pytest.raises(APIException) as inactive_exc:
            await user_service.authenticate_supabase_oauth(db, valid_token)
    assert inactive_exc.value.status_code == 401
    assert inactive_exc.value.code == "ACCOUNT_INACTIVE"

    # Non-Google provider -> 403 UNSUPPORTED_OAUTH_PROVIDER
    github_token = _make_hs256_supabase_token(secret, provider="github")
    with patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret):
        with pytest.raises(APIException) as prov_exc:
            await verify_supabase_access_token(github_token)
    assert prov_exc.value.status_code == 403
    assert prov_exc.value.code == "UNSUPPORTED_OAUTH_PROVIDER"

    # Unverified email -> 403 EMAIL_NOT_VERIFIED
    unverified_token = _make_hs256_supabase_token(secret, email_verified=False)
    with patch("app.core.supabase_auth.settings.SUPABASE_JWT_SECRET", secret):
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
