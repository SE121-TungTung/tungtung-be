import re
from pydantic import BaseModel, Field, field_validator
from typing import Optional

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

class DualHookRequest(BaseModel):
    full_name: str
    email: str
    phone: Optional[str] = None
    guest_session_id: str
    password: Optional[str] = Field(default=None, min_length=8, max_length=128)

    @field_validator("phone")
    @classmethod
    def validate_optional_phone(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        if not re.match(r"^0\d{9}$", cleaned):
            raise ValueError("Số điện thoại không hợp lệ (cần 10 chữ số, bắt đầu bằng 0)")
        return cleaned

    @field_validator("password")
    @classmethod
    def validate_optional_password(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        if len(v) < 8:
            raise ValueError("Mật khẩu phải có ít nhất 8 ký tự")
        if not any(c.isupper() for c in v):
            raise ValueError("Mật khẩu phải có ít nhất 1 chữ in hoa")
        if not any(c.islower() for c in v):
            raise ValueError("Mật khẩu phải có ít nhất 1 chữ thường")
        if not any(c.isdigit() for c in v):
            raise ValueError("Mật khẩu phải có ít nhất 1 chữ số")
        return v