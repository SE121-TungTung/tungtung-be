from sqlalchemy import Column, String, Enum, Boolean, Date, Text, Integer, TIMESTAMP, Index, text, Numeric
from sqlalchemy.dialects.postgresql import JSONB
from app.models.base import BaseModel
import enum

class UserRole(enum.Enum):
    STUDENT = "student"
    TEACHER = "teacher"
    TA = "ta"
    OFFICE_ADMIN = "office_admin"
    CENTER_ADMIN = "center_admin"
    SYSTEM_ADMIN = "system_admin"
    GUEST = "guest"  # Tài khoản tạm, hết hạn sau 30 ngày
    GUEST_STUDENT = "guest_student"  # Tài khoản Guest đã nhập thông tin (Lead)

class UserStatus(enum.Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    SUSPENDED = "suspended"
    PENDING_ACTIVATION = "pending_activation"

class User(BaseModel):
    __tablename__ = "users"
    __table_args__ = (
        # Enforce email uniqueness only for non-deleted users (deleted_at IS NULL)
        Index('uq_users_email_not_deleted', 'email', unique=True, postgresql_where=text('deleted_at IS NULL')),
        Index('uq_users_supabase_uid_not_deleted', 'supabase_uid', unique=True, postgresql_where=text('supabase_uid IS NOT NULL AND deleted_at IS NULL')),
    )

    # Basic info
    email = Column(String(255), nullable=False, index=True)
    password_hash = Column(String(255), nullable=True)
    supabase_uid = Column(String(128), nullable=True)
    auth_provider = Column(String(32), nullable=False, server_default='local', default='local')
    role = Column(Enum(UserRole, values_callable=lambda obj: [e.value for e in obj], 
        native_enum=False, length=32, name='user_role'), default=UserRole.STUDENT, nullable=False)
    status = Column(Enum(UserStatus, values_callable=lambda obj: [e.value for e in obj], 
        native_enum=False, name='user_status'), default=UserStatus.ACTIVE, nullable=False)
    
    # Personal info
    first_name = Column(String(100), nullable=False)
    last_name = Column(String(100), nullable=False)
    phone = Column(String(20), index=True)
    avatar_url = Column(Text)
    date_of_birth = Column(Date)
    address = Column(Text)
    
    # Additional data
    emergency_contact = Column(JSONB)  # {name, phone, relationship}
    preferences = Column(JSONB, default={})
    # Teacher scheduling attributes (CSOP HC4, HC5, HC9, P_load)
    teacher_type = Column(String(20), nullable=True, default="local")  # 'native' | 'local'
    contract_type = Column(String(20), nullable=True, default="full_time")  # 'full_time' | 'part_time'
    scheduling_profile = Column(JSONB, nullable=True, default=dict)
    # scheduling_profile structure:
    # {
    #   "max_daily_minutes": 240, "max_weekly_minutes": 1200, "min_weekly_minutes": 0,
    #   "qualified_course_types": ["ielts", "toeic"], "qualified_levels": ["intermediate"],
    #   "preferred_time_period": "morning"  # "morning" | "afternoon" | "evening"
    # }

    
    # Security
    last_login = Column(TIMESTAMP(timezone=True))
    is_first_login = Column(Boolean, default=True)
    must_change_password = Column(Boolean, default=False)
    failed_login_attempts = Column(Integer, default=0)
    locked_until = Column(TIMESTAMP(timezone=True))
    wallet_balance = Column(Numeric(12, 2), nullable=False, default=0.00)

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def username(self) -> str:
        return self.email.split("@")[0] if self.email else ""

    @property
    def has_password(self) -> bool:
        return bool(self.password_hash)

    @property
    def google_linked(self) -> bool:
        return bool(self.supabase_uid)


# class PasswordResetToken(BaseModel):
#     __tablename__ = "password_reset_tokens"
    
#     user_id = Column(UUID, nullable=False, index=True)
#     token = Column(String(255), unique=True, nullable=False, index=True)
#     expires_at = Column(TIMESTAMP(timezone=True), nullable=False)
#     used = Column(Boolean, default=False)

class PasswordResetOTP(BaseModel):
    __tablename__ = "password_reset_otps"
    
    email = Column(String(255), nullable=False, index=True)
    otp_code = Column(String(6), nullable=False)
    expires_at = Column(TIMESTAMP(timezone=True), nullable=False)
    used = Column(Boolean, default=False)
    attempts = Column(Integer, default=0)
    max_attempts = Column(Integer, default=3)