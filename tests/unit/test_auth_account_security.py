from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.exceptions import APIException
from app.core.otp_store import password_setup_otp_store
from app.core.supabase_auth import SupabaseClaims
from app.main import app
from app.models.user import User, UserRole, UserStatus
from app.schemas.system.user import UserResponse
from app.services.system.user_service import user_service


@pytest.fixture(autouse=True)
def _clean_otp_store(monkeypatch):
    password_setup_otp_store.clear_memory()
    monkeypatch.setattr("app.core.otp_store.redis_manager.redis_client", None)
    yield
    password_setup_otp_store.clear_memory()


def _make_user_ns(**overrides):
    defaults = {
        "id": uuid4(),
        "email": "learner@example.com",
        "first_name": "Lan",
        "last_name": "Nguyen",
        "password_hash": None,
        "supabase_uid": "supa-123",
        "auth_provider": "google",
        "role": UserRole.GUEST_STUDENT,
        "status": UserStatus.ACTIVE,
        "preferences": {},
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


@pytest.mark.asyncio
async def test_request_password_setup_otp_rejects_when_password_exists():
    user = _make_user_ns(password_hash="hashed")
    with pytest.raises(APIException) as exc:
        await user_service.request_password_setup_otp(MagicMock(), user)
    assert exc.value.status_code == 400
    assert exc.value.code == "PASSWORD_ALREADY_SET"


@pytest.mark.asyncio
async def test_request_password_setup_otp_sends_and_revokes_on_failure():
    user = _make_user_ns()
    with patch(
        "app.services.system.user_service.email_service.send_password_setup_otp_email",
        new=AsyncMock(return_value=True),
    ) as send_mock:
        res = await user_service.request_password_setup_otp(MagicMock(), user)
    assert res["sent"] is True
    assert res["expires_in_seconds"] > 0
    send_mock.assert_awaited_once()

    password_setup_otp_store.clear_memory()
    with patch(
        "app.services.system.user_service.email_service.send_password_setup_otp_email",
        new=AsyncMock(return_value=False),
    ):
        with pytest.raises(APIException) as exc:
            await user_service.request_password_setup_otp(MagicMock(), user)
    assert exc.value.status_code == 503
    assert exc.value.code == "EMAIL_DELIVERY_FAILED"
    assert user.email not in password_setup_otp_store._memory_otps


@pytest.mark.asyncio
async def test_confirm_password_setup_success_and_wrong_otp():
    user = _make_user_ns()
    db = MagicMock()
    otp = await password_setup_otp_store.issue_otp(user.email)

    with pytest.raises(APIException) as bad_exc:
        await user_service.confirm_password_setup(db, user, "000000", "StrongPass1")
    assert bad_exc.value.status_code == 400
    assert bad_exc.value.code == "OTP_INVALID_OR_EXPIRED"

    updated_user = _make_user_ns(password_hash="new-hash")
    with patch.object(user_service.repository, "update_password", return_value=updated_user) as upd:
        result = await user_service.confirm_password_setup(db, user, otp, "StrongPass1")

    assert result is updated_user
    upd.assert_called_once_with(db, user, "StrongPass1")
    db.commit.assert_called_once()
    assert user.email not in password_setup_otp_store._memory_otps


@pytest.mark.asyncio
async def test_unlink_google_account_requires_password_and_sets_flag():
    db = MagicMock()
    user_no_pwd = _make_user_ns(password_hash=None, supabase_uid="supa-1")
    with pytest.raises(APIException) as exc:
        await user_service.unlink_google_account(db, user_no_pwd)
    assert exc.value.status_code == 400
    assert exc.value.code == "PASSWORD_REQUIRED_BEFORE_UNLINK"

    user_with_pwd = _make_user_ns(password_hash="hashed", supabase_uid="supa-1", preferences={"a": 1})
    result = await user_service.unlink_google_account(db, user_with_pwd)
    assert result.supabase_uid is None
    assert result.preferences["oauth_google_unlinked"] is True
    assert result.preferences["a"] == 1
    db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_link_google_account_conflict_and_success():
    db = MagicMock()
    current_user = _make_user_ns(supabase_uid=None, password_hash="hashed", preferences={"oauth_google_unlinked": True})
    other_user = _make_user_ns(supabase_uid="supa-taken")
    claims = SupabaseClaims(
        sub="supa-taken",
        email="learner@example.com",
        provider="google",
        email_verified=True,
        full_name="Lan Nguyen",
        avatar_url=None,
    )

    with (
        patch("app.services.system.user_service.verify_supabase_access_token", new=AsyncMock(return_value=claims)),
        patch.object(user_service.repository, "get_by_supabase_uid", return_value=other_user),
    ):
        with pytest.raises(APIException) as exc:
            await user_service.link_google_account(db, current_user, "token-1234567890")
    assert exc.value.status_code == 409
    assert exc.value.code == "GOOGLE_ALREADY_LINKED"

    with (
        patch("app.services.system.user_service.verify_supabase_access_token", new=AsyncMock(return_value=claims)),
        patch.object(user_service.repository, "get_by_supabase_uid", return_value=None),
        patch.object(user_service.repository, "get_by_email", return_value=current_user),
    ):
        linked = await user_service.link_google_account(db, current_user, "token-1234567890")

    assert linked.supabase_uid == "supa-taken"
    assert "oauth_google_unlinked" not in linked.preferences
    db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_authenticate_supabase_oauth_blocks_unlinked_email_match():
    db = MagicMock()
    existing_unlinked = _make_user_ns(
        supabase_uid=None,
        password_hash="hashed",
        preferences={"oauth_google_unlinked": True},
    )
    claims = SupabaseClaims(
        sub="supa-new",
        email=existing_unlinked.email,
        provider="google",
        email_verified=True,
        full_name="Lan Nguyen",
        avatar_url=None,
    )

    with (
        patch("app.services.system.user_service.verify_supabase_access_token", new=AsyncMock(return_value=claims)),
        patch.object(user_service.repository, "get_by_supabase_uid", return_value=None),
        patch.object(user_service.repository, "get_by_email", return_value=existing_unlinked),
    ):
        with pytest.raises(APIException) as exc:
            await user_service.authenticate_supabase_oauth(db, "token-1234567890")
    assert exc.value.status_code == 403
    assert exc.value.code == "GOOGLE_LINK_DISABLED"


def test_user_response_exposes_has_password_and_google_linked():
    now = datetime.now(timezone.utc)
    user_obj = User(
        id=uuid4(),
        email="g@example.com",
        first_name="Minh",
        last_name="Le",
        password_hash=None,
        supabase_uid="supa-abc",
        auth_provider="google",
        role=UserRole.GUEST_STUDENT,
        status=UserStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )
    resp = UserResponse.model_validate(user_obj)
    assert resp.auth_provider == "google"
    assert resp.has_password is False
    assert resp.google_linked is True
    assert "supabase_uid" not in resp.model_dump()


def test_password_reset_request_returns_generic_message_for_unknown_email():
    db_mock = MagicMock()
    app.dependency_overrides[get_db] = lambda: db_mock
    try:
        with patch.object(user_service, "request_password_reset", new=AsyncMock(return_value=False)):
            client = TestClient(app)
            resp = client.post("/api/v1/auth/password-reset/request", json={"email": "nobody@example.com"})
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert resp.status_code == 200
    body = resp.json()
    assert body["data"]["message"] == "Nếu email đã được đăng ký, bạn sẽ nhận được mã OTP đặt lại mật khẩu."
    assert "not registered" not in body["data"]["message"].lower()
