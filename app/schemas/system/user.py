import json
from pydantic import BaseModel, EmailStr, Field, field_validator
from typing import Optional, Dict, Any, List
from datetime import datetime, date, time
from app.models.user import UserRole, UserStatus
from uuid import UUID
from fastapi import Form


# Base schemas
class UserBase(BaseModel):
    email: EmailStr
    first_name: str = Field(..., min_length=1, max_length=100)
    last_name: str = Field(..., min_length=1, max_length=100)
    phone: Optional[str] = Field(None, pattern=r'^\+?[0-9\s\-\(\)]{10,15}$')
    date_of_birth: Optional[date] = None
    address: Optional[str] = None

class UserCreate(UserBase):
    role: UserRole = UserRole.STUDENT
    teacher_type: Optional[str] = Field(None, pattern="^(native|local)$")
    contract_type: Optional[str] = Field(None, pattern="^(full_time|part_time)$")
    scheduling_profile: Optional[Dict[str, Any]] = None
    
class UserBulkCreate(BaseModel):
    email: EmailStr
    first_name: str
    last_name: str
    role: UserRole = UserRole.STUDENT
    class_id: Optional[UUID] = None

class BulkImportRequest(BaseModel):
    """Schema đại diện cho toàn bộ request Bulk Import."""
    users: List[UserBulkCreate] # Đây là danh sách các users cần tạo

class UserUpdate(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    emergency_contact: Optional[Dict[str, Any]] = None
    preferences: Optional[Dict[str, Any]] = None
    teacher_type: Optional[str] = Field(None, pattern="^(native|local)$")
    contract_type: Optional[str] = Field(None, pattern="^(full_time|part_time)$")
    scheduling_profile: Optional[Dict[str, Any]] = None

class UserUpdateForm(BaseModel):
    first_name: Optional[str] = Form(None)
    last_name: Optional[str] = Form(None)
    phone: Optional[str] = Form(None)
    address: Optional[str] = Form(None)
    emergency_contact: Optional[str] = Form(None)
    preferences: Optional[str] = Form(None)
    teacher_type: Optional[str] = Form(None)
    contract_type: Optional[str] = Form(None)
    scheduling_profile: Optional[str] = Form(None)
    
    def to_update_schema(self, user_update_schema_class):
        data = self.model_dump(exclude_none=True)
        for json_key in ("emergency_contact", "preferences", "scheduling_profile"):
            raw_val = data.get(json_key)
            if isinstance(raw_val, str):
                stripped = raw_val.strip()
                if not stripped:
                    data.pop(json_key, None)
                else:
                    data[json_key] = json.loads(stripped)
        return user_update_schema_class(**data)

def _validate_password_strength(v: str) -> str:
    if len(v) < 8:
        raise ValueError('Password must be at least 8 characters long')
    if not any(c.isupper() for c in v):
        raise ValueError('Password must contain at least one uppercase letter')
    if not any(c.islower() for c in v):
        raise ValueError('Password must contain at least one lowercase letter')
    if not any(c.isdigit() for c in v):
        raise ValueError('Password must contain at least one digit')
    return v


class UserPasswordUpdate(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=8)

    @field_validator('new_password')
    def validate_password(cls, v):
        return _validate_password_strength(v)


class PasswordSetupOtpResponse(BaseModel):
    sent: bool
    expires_in_seconds: int


class PasswordSetupConfirm(BaseModel):
    otp_code: str = Field(..., min_length=6, max_length=6)
    new_password: str = Field(..., min_length=8)

    @field_validator('new_password')
    def validate_password(cls, v):
        return _validate_password_strength(v)


class GoogleLinkRequest(BaseModel):
    supabase_access_token: str = Field(..., min_length=10)


class UserResponse(UserBase):
    id: UUID
    role: UserRole
    status: UserStatus
    auth_provider: Optional[str] = None
    has_password: bool = False
    google_linked: bool = False
    avatar_url: Optional[str] = None
    last_login: Optional[datetime] = None
    emergency_contact: Optional[Dict[str, Any]] = None
    preferences: Optional[Dict[str, Any]] = None
    teacher_type: Optional[str] = None
    contract_type: Optional[str] = None
    scheduling_profile: Optional[Dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime
    
    model_config = {
        "from_attributes": True,
        "json_encoders": {
            UUID: str   # ép UUID về string khi trả JSON
        }
    }

class UserMiniResponse(BaseModel):
    id: UUID
    full_name: str
    email: Optional[str] = None
    avatar_url: Optional[str] = None

    model_config = {
        "from_attributes": True,
        "json_encoders": {
            UUID: str   # ép UUID về string khi trả JSON
        }
    }


class TeacherDirectoryItem(BaseModel):
    id: UUID
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    email: str
    avatar_url: Optional[str] = None

    model_config = {
        "from_attributes": True,
        "json_encoders": {
            UUID: str
        }
    }

class ClassSessionResponse(BaseModel):
    id: UUID
    class_id: UUID
    
    # Cho phép null vì room và substitute_teacher có thể null trong DB
    room_id: Optional[UUID] = None
    teacher_id: UUID
    substitute_teacher_id: Optional[UUID] = None

    # Time info
    session_date: date
    start_time: time
    end_time: time
    time_slots: List[int]

    # Content
    topic: Optional[str] = None
    description: Optional[str] = None
    
    # JSONB fields: 
    # materials default là list trong DB, homework có thể là dict hoặc list tùy logic
    materials: List[Any] = [] 
    homework: Optional[Any] = None

    # Status
    # Đảm bảo bạn đã import SessionStatus, nếu chưa thì thay bằng str tạm thời
    status: Any # Thay Any bằng SessionStatus nếu đã import
    attendance_taken: bool
    student_checked_in: Optional[bool] = None
    notes: Optional[str] = None

    # Actual times
    actual_start_time: Optional[datetime] = None
    actual_end_time: Optional[datetime] = None

    # QR Code fields
    qr_token: Optional[str] = None
    qr_expires_at: Optional[datetime] = None

    # P2: Session journal & make-up linkage
    lesson_summary: Optional[str] = None
    homework_assigned: Optional[str] = None
    makeup_for_session_id: Optional[UUID] = None

    class Config:
        from_attributes = True

class ClassWithMembersResponse(BaseModel):
    id: UUID
    name: str
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    status: Optional[str] = None
    course_name: Optional[str] = None
    room_name: Optional[str] = None
    teacher: Optional[UserMiniResponse] = None
    students: List[UserMiniResponse] = []
    sessions: List[ClassSessionResponse] = []

    model_config = {
        "from_attributes": True,
        "json_encoders": {
            UUID: str   # ép UUID về string khi trả JSON
        }
    }

class UserListResponse(BaseModel):
    users: list[UserResponse]
    total: int
    page: int
    size: int
    pages: int

    model_config = {
        "from_attributes": True
    }

class TargetBandRequest(BaseModel):
    target_band: Optional[float] = None
    target_cefr: Optional[str] = None

