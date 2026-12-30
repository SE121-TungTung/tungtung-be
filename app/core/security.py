from datetime import datetime, timedelta, timezone
from typing import Any, Union, Optional
from jose import jwt, JWTError
from passlib.context import CryptContext
from fastapi import HTTPException, status, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from app.core.config import settings
from app.core.database import get_db
from app.models.user import User, PasswordResetOTP
import secrets

db = get_db()

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
security = HTTPBearer(auto_error=False)

def create_refresh_token(subject: Union[str, Any]) -> str:
    """Create refresh token (long-lived for remember me)"""
    expire = datetime.now(timezone.utc) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    
    to_encode = {
        "exp": expire, 
        "sub": str(subject), 
        "type": "refresh",
        "jti": secrets.token_urlsafe(32)  # Unique token ID
    }
    encoded_jwt = jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    return encoded_jwt


# In-memory set of revoked refresh token JTIs. This keeps the implementation simple
# and avoids a DB migration; in production you should persist revocations (e.g. Redis or DB).
revoked_refresh_jtis = set()


def revoke_refresh_token(token: str) -> bool:
    """Revoke a refresh token by decoding its JTI and storing it in the revoked set.
    Returns True if the token was successfully revoked, False otherwise (invalid token)."""
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        jti = payload.get("jti")
        if not jti:
            return False
        revoked_refresh_jtis.add(jti)
        return True
    except JWTError:
        return False


def is_refresh_token_revoked(jti: str) -> bool:
    """Return True if the given JTI has been revoked."""
    if not jti:
        return False
    return jti in revoked_refresh_jtis


def get_jti_from_token(token: str) -> Optional[str]:
    """Extract the JTI from a token without checking revocation; returns None if invalid."""
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        return payload.get("jti")
    except JWTError:
        return None

def create_password_reset_token(email: str, db: Session, *, commit: bool = True) -> str:
    """Create a cryptographically random 6-digit password reset OTP and invalidate prior unused OTPs."""
    normalized_email = (email or "").strip().lower()
    otp_code = f"{secrets.randbelow(1_000_000):06d}"

    (
        db.query(PasswordResetOTP)
        .filter(
            func.lower(PasswordResetOTP.email) == normalized_email,
            or_(PasswordResetOTP.used.is_(False), PasswordResetOTP.used.is_(None)),
            PasswordResetOTP.deleted_at.is_(None),
        )
        .update({"used": True}, synchronize_session=False)
    )

    expire_minutes = settings.RESET_TOKEN_EXPIRE_MINUTES or 30
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=expire_minutes)
    otp = PasswordResetOTP(
        email=normalized_email,
        otp_code=otp_code,
        expires_at=expires_at,
        used=False,
    )
    db.add(otp)
    if commit:
        db.commit()
    else:
        db.flush()

    return otp_code


def verify_password_reset_token(
    token: str,
    db: Session,
    *,
    mark_used: bool = False,
) -> Optional[str]:
    """Verify the latest unused, non-expired password reset OTP and optionally mark it used."""
    cleaned_token = (token or "").strip()
    if not cleaned_token:
        return None

    otp = (
        db.query(PasswordResetOTP)
        .filter(
            PasswordResetOTP.otp_code == cleaned_token,
            PasswordResetOTP.used.is_(False),
            PasswordResetOTP.deleted_at.is_(None),
        )
        .order_by(PasswordResetOTP.created_at.desc())
        .first()
    )

    if not otp or not otp.expires_at:
        return None

    expires_at = otp.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if datetime.now(timezone.utc) > expires_at:
        return None

    if mark_used:
        otp.used = True

    return otp.email

def create_access_token(
    subject: Union[str, Any], expires_delta: Optional[timedelta] = None
) -> str:
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(
            minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES
        )
    to_encode = {"exp": expire, "sub": str(subject)}
    encoded_jwt = jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    return encoded_jwt

def verify_password(plain_password: str, hashed_password: Optional[str]) -> bool:
    if not hashed_password:
        return False
    return pwd_context.verify(plain_password, hashed_password)

def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)

def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
) -> User:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    
    if not credentials:
        raise credentials_exception
        
    try:
        payload = jwt.decode(
            credentials.credentials, settings.SECRET_KEY, algorithms=[settings.ALGORITHM]
        )
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception
        
    user = db.query(User).filter(User.email == username, User.deleted_at.is_(None)).first()
    if user is None:
        raise credentials_exception
    return user