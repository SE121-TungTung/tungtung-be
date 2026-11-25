from typing import Tuple, Optional
import string
import secrets
from datetime import date, timedelta
from fastapi import Depends, HTTPException, status, Query
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.user import User, UserRole, UserStatus
from jose import jwt, JWTError
from app.core.config import settings

def get_current_active_user(
    current_user: User = Depends(get_current_user)
) -> User:
    if current_user.status != UserStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, 
            detail="Inactive user"
        )
    return current_user

def get_current_admin_user(
    current_user: User = Depends(get_current_active_user)
) -> User:
    if current_user.role not in [UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not enough permissions"
        )
    return current_user

def require_role(required_role: UserRole | list[UserRole]):
    def role_checker(current_user: User = Depends(get_current_active_user)) -> User:
        if isinstance(required_role, list):
            if current_user.role not in required_role:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Not enough permissions"
                )
        else:
            if current_user.role != required_role:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Not enough permissions"
                )
        return current_user
    return role_checker

def get_current_teacher_or_admin(
    current_user: User = Depends(get_current_active_user)
) -> User:
    allowed_roles = [UserRole.TEACHER, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN]
    if current_user.role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not enough permissions"
        )
    return current_user

def get_current_teacher_ta_or_admin(
    current_user: User = Depends(get_current_active_user)
) -> User:
    allowed_roles = [UserRole.TEACHER, UserRole.TA, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN]
    if current_user.role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not enough permissions"
        )
    return current_user

def require_any_role(*roles: UserRole):
    """Allow any of the specified roles."""
    def role_checker(current_user: User = Depends(get_current_active_user)) -> User:
        if current_user.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not enough permissions"
            )
        return current_user
    return role_checker

def require_non_guest(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """Chặn Guest truy cập các tính năng yêu cầu tài khoản thật.
    Dùng cho: tham gia lớp học, chat giáo viên, xem hồ sơ cá nhân đầy đủ, v.v.
    """
    if current_user.role in [UserRole.GUEST, UserRole.GUEST_STUDENT]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This feature is not available for guest accounts. Please register to continue."
        )
    return current_user

def get_current_week_range() -> Tuple[date, date]:
    today = date.today()
    # today.weekday() trả về 0 cho Thứ Hai, 6 cho Chủ Nhật
    days_to_monday = today.weekday() 
    
    start_of_week = today - timedelta(days=days_to_monday)
    # Giả sử tuần kết thúc vào Chủ Nhật
    end_of_week = start_of_week + timedelta(days=6) 
    
    return start_of_week, end_of_week

def generate_strong_password(length=12):
    """Tạo mật khẩu tạm thời ngẫu nhiên và mạnh."""
    
    # 1. Định nghĩa các bộ ký tự
    letters = string.ascii_letters
    digits = string.digits
    special_chars = '!@#$%^&*'
    
    # 2. Đảm bảo mật khẩu chứa ít nhất 1 ký tự từ mỗi loại
    password = [
        secrets.choice(string.ascii_uppercase), # Chữ hoa
        secrets.choice(string.ascii_lowercase), # Chữ thường
        secrets.choice(digits),                 # Số
        secrets.choice(special_chars)           # Ký tự đặc biệt
    ]
    
    # 3. Điền vào phần còn lại của mật khẩu
    all_chars = letters + digits + special_chars
    remaining_length = length - len(password)
    password.extend(secrets.choice(all_chars) for _ in range(remaining_length))
    
    # 4. Trộn lẫn các ký tự và trả về
    secrets.SystemRandom().shuffle(password)
    return "".join(password)

async def get_current_user_from_token(token: str):
    """
    Validate JWT token and return user
    Used for WebSocket authentication
    """
    try:
        payload = jwt.decode(
            token, 
            settings.SECRET_KEY, 
            algorithms=[settings.ALGORITHM]
        )
        email: str = payload.get("sub")
        if email is None:
            raise HTTPException(401, "Invalid token")
        
        from app.services.system.user_service import user_service
        from sqlalchemy.orm import Session
        from app.core.database import SessionLocal
        
        db = SessionLocal()
        try:
            user = await user_service.get_user_by_email(db, email)
            if not user:
                raise HTTPException(401, "User not found")
            return user
        finally:
            db.close()
            
    except JWTError:
        raise HTTPException(401, "Could not validate credentials")

from fastapi.security import OAuth2PasswordBearer
oauth2_scheme_optional = OAuth2PasswordBearer(tokenUrl=f"{settings.API_V1_STR}/auth/login", auto_error=False)

async def get_current_user_optional(
    db: Session = Depends(get_db),
    token: str = Depends(oauth2_scheme_optional)
) -> User | None:
    if not token:
        return None
    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM]
        )
        email: str = payload.get("sub")
        if email is None:
            return None
    except JWTError:
        return None
    
    from app.services.system.user_service import user_service
    user = await user_service.get_user_by_email(db, email=email)
    if user is None:
        return None
    return user

# Common query parameters
class CommonQueryParams:
    def __init__(
        self,
        page: int = Query(1, ge=1, description="Trang hiện tại (bắt đầu từ 1)"),
        limit: Optional[int] = Query(None, ge=1, le=1000, description="Số lượng bản ghi trên mỗi trang"),
        size: Optional[int] = Query(None, ge=1, le=1000, description="Số lượng bản ghi trên mỗi trang (alias của limit)"),
    ):
        self.page = page
        effective_limit = limit if limit is not None else (size if size is not None else 20)
        self.limit = effective_limit
        self.size = effective_limit

    @property
    def skip(self) -> int:
        """Tự động tính toán offset cho SQLAlchemy"""
        return (self.page - 1) * self.limit
