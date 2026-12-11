from typing import Optional
from pydantic import BaseModel, Field, field_validator

from app.core.email_validators import (
    normalize_and_validate_email,
    validate_optional_vn_phone,
    validate_password_policy,
)


def _normalize_full_name(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Họ và tên không hợp lệ")
    cleaned = " ".join(value.strip().split())
    if len(cleaned) < 2:
        raise ValueError("Họ và tên phải có ít nhất 2 ký tự")
    return cleaned


class Token(BaseModel):
    access_token: str
    refresh_token: Optional[str] = None
    token_type: str = "bearer"

class TokenData(BaseModel):
    username: Optional[str] = None

class LoginRequest(BaseModel):
    email: str
    password: str
    remember_me: Optional[bool] = False
    guest_session_id: Optional[str] = None

class LoginResponse(Token):
    is_first_login: bool

class PasswordResetRequest(BaseModel):
    email: str

class PasswordResetConfirm(BaseModel):
    token: str
    new_password: str

class RefreshTokenRequest(BaseModel):
    refresh_token: str

class PasswordResetResponse(BaseModel):
    message: str
    detail: Optional[str] = None


class RegisterOtpRequest(BaseModel):
    """Payload to request a 6-digit registration OTP via email."""

    email: str
    full_name: str = Field(..., min_length=2, max_length=200)

    @field_validator("email")
    @classmethod
    def validate_email_field(cls, value: str) -> str:
        return normalize_and_validate_email(value)

    @field_validator("full_name")
    @classmethod
    def validate_full_name_field(cls, value: str) -> str:
        return _normalize_full_name(value)


class RegisterOtpResponse(BaseModel):
    """Response metadata returned after requesting a registration OTP."""

    sent: bool
    sandbox_mode: bool = False
    mode: str
    expires_in_seconds: int


class RegisterRequest(BaseModel):
    """Payload for self-registering a GUEST_STUDENT account."""

    full_name: str = Field(..., min_length=2, max_length=200)
    email: str
    password: str = Field(..., min_length=8, max_length=128)
    phone: Optional[str] = None
    otp_code: Optional[str] = Field(default=None, min_length=6, max_length=6)
    guest_session_id: Optional[str] = None

    @field_validator("full_name")
    @classmethod
    def validate_full_name_field(cls, value: str) -> str:
        return _normalize_full_name(value)

    @field_validator("email")
    @classmethod
    def validate_email_field(cls, value: str) -> str:
        return normalize_and_validate_email(value)

    @field_validator("password")
    @classmethod
    def validate_password_field(cls, value: str) -> str:
        return validate_password_policy(value)

    @field_validator("phone")
    @classmethod
    def validate_phone_field(cls, value: Optional[str]) -> Optional[str]:
        return validate_optional_vn_phone(value)

    @field_validator("otp_code", mode="before")
    @classmethod
    def normalize_otp_code(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @field_validator("otp_code")
    @classmethod
    def validate_otp_digits(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not value.isdigit():
            raise ValueError("Mã OTP phải gồm 6 chữ số")
        return value

    @field_validator("guest_session_id", mode="before")
    @classmethod
    def normalize_guest_session_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None


class SupabaseOAuthRequest(BaseModel):
    """Payload for exchanging a Supabase Google OAuth token for a TungTung JWT."""

    supabase_access_token: str = Field(..., min_length=1)
    guest_session_id: Optional[str] = None

    @field_validator("supabase_access_token")
    @classmethod
    def validate_access_token(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("supabase_access_token không được để trống")
        return cleaned

    @field_validator("guest_session_id", mode="before")
    @classmethod
    def normalize_guest_session_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None