import re
from typing import Optional
from email_validator import EmailNotValidError, validate_email

DISPOSABLE_EMAIL_DOMAINS: set[str] = {
    "mailinator.com",
    "guerrillamail.com",
    "10minutemail.com",
    "tempmail.com",
    "temp-mail.org",
    "yopmail.com",
    "trashmail.com",
    "sharklasers.com",
    "dispostable.com",
    "fakeinbox.com",
    "getnada.com",
    "throwaway.email",
}


def normalize_and_validate_email(email: str) -> str:
    """Normalize email and validate RFC format plus disposable domain rejection."""
    if not isinstance(email, str) or not email.strip():
        raise ValueError("Email không được để trống")

    cleaned = email.strip().lower()
    try:
        info = validate_email(cleaned, check_deliverability=False)
    except EmailNotValidError as exc:
        raise ValueError("Định dạng email không hợp lệ") from exc

    normalized = info.normalized.lower()
    domain = normalized.rsplit("@", 1)[-1]
    if domain in DISPOSABLE_EMAIL_DOMAINS:
        raise ValueError("Vui lòng sử dụng email cá nhân hợp lệ, không dùng email tạm thời")
    return normalized


def validate_password_policy(password: str) -> str:
    """Enforce strong password rules without leading/trailing whitespace."""
    if not isinstance(password, str) or not password:
        raise ValueError("Mật khẩu không được để trống")
    if password != password.strip():
        raise ValueError("Mật khẩu không được chứa khoảng trắng ở đầu hoặc cuối")
    if len(password) < 8 or len(password) > 128:
        raise ValueError("Mật khẩu phải có từ 8 đến 128 ký tự")
    if not any(ch.isupper() for ch in password):
        raise ValueError("Mật khẩu phải có ít nhất 1 chữ in hoa")
    if not any(ch.islower() for ch in password):
        raise ValueError("Mật khẩu phải có ít nhất 1 chữ thường")
    if not any(ch.isdigit() for ch in password):
        raise ValueError("Mật khẩu phải có ít nhất 1 chữ số")
    return password


def validate_optional_vn_phone(phone: Optional[str]) -> Optional[str]:
    """Validate optional Vietnamese 10-digit phone number starting with 0."""
    if phone is None:
        return None
    cleaned = phone.strip()
    if not cleaned:
        return None
    if not re.match(r"^0\d{9}$", cleaned):
        raise ValueError("Số điện thoại không hợp lệ (cần 10 chữ số, bắt đầu bằng 0)")
    return cleaned
