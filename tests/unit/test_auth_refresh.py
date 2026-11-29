import pytest
from unittest.mock import MagicMock, patch

from app.core.exceptions import APIException
from app.core.security import create_access_token, create_refresh_token, revoked_refresh_jtis
from app.models.user import User, UserStatus
from app.routers.auth import refresh_token
from app.schemas.system.token import RefreshTokenRequest


@pytest.mark.asyncio
async def test_refresh_token_succeeds_for_enum_active_user():
    email = "student.active@tungtung.edu.vn"
    token = create_refresh_token(subject=email)

    mock_user = MagicMock(spec=User)
    mock_user.email = email
    mock_user.status = UserStatus.ACTIVE

    mock_db = MagicMock()
    with patch("app.routers.auth.user_repository.get_by_email", return_value=mock_user):
        resp = await refresh_token(
            refresh_data=RefreshTokenRequest(refresh_token=token),
            db=mock_db,
        )

    assert resp.data["access_token"]
    assert resp.data["refresh_token"] == token
    assert resp.data["token_type"] == "bearer"


@pytest.mark.asyncio
async def test_refresh_token_rejects_inactive_user():
    email = "student.inactive@tungtung.edu.vn"
    token = create_refresh_token(subject=email)

    mock_user = MagicMock(spec=User)
    mock_user.email = email
    mock_user.status = UserStatus.SUSPENDED

    with patch("app.routers.auth.user_repository.get_by_email", return_value=mock_user):
        with pytest.raises(APIException) as exc:
            await refresh_token(
                refresh_data=RefreshTokenRequest(refresh_token=token),
                db=MagicMock(),
            )
    assert exc.value.status_code == 401
    assert exc.value.code == "USER_INACTIVE"


@pytest.mark.asyncio
async def test_refresh_token_rejects_access_token_type():
    token = create_access_token(subject="student@tungtung.edu.vn")
    with pytest.raises(APIException) as exc:
        await refresh_token(
            refresh_data=RefreshTokenRequest(refresh_token=token),
            db=MagicMock(),
        )
    assert exc.value.status_code == 401
    assert exc.value.code == "INVALID_TOKEN_TYPE"


@pytest.mark.asyncio
async def test_refresh_token_rejects_revoked_jti():
    from app.core.security import revoke_refresh_token

    token = create_refresh_token(subject="loggedout@tungtung.edu.vn")
    assert revoke_refresh_token(token) is True
    try:
        with pytest.raises(APIException) as exc:
            await refresh_token(
                refresh_data=RefreshTokenRequest(refresh_token=token),
                db=MagicMock(),
            )
        assert exc.value.status_code == 401
        assert exc.value.code == "TOKEN_REVOKED"
    finally:
        revoked_refresh_jtis.clear()
