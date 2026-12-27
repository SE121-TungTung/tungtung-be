from pydantic import BaseModel, Field, UUID4, field_validator
from typing import Optional, Any, List
from datetime import date, datetime
from decimal import Decimal

class ClassBase(BaseModel):
    name: str
    course_id: UUID4
    teacher_id: UUID4
    substitute_teacher_id: Optional[UUID4] = None
    ta_id: Optional[UUID4] = None
    room_id: Optional[UUID4] = None
    start_date: date
    end_date: date
    preferred_slots: Any = []    # [{"day":"monday","slots":[1,2]}]
    unavailable_slots: Any = []  # [{"day":"wednesday","slots":[1,2,3,4,5,6]}]
    max_students: int
    current_students: int
    fee_amount: Decimal
    sessions_per_week: int
    session_duration_minutes: Optional[int] = Field(None, ge=15, le=360)
    weekly_pattern: Optional[str] = None
    enforce_same_start_time: bool = False
    eligible_teacher_ids: Optional[List[UUID4]] = None
    shared_student_group_id: Optional[str] = None
    is_online: bool = False
    online_meeting_url: Optional[str] = None
    status: str
    notes: Optional[str]

    @field_validator("session_duration_minutes")
    @classmethod
    def validate_session_duration_multiple(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v % 15 != 0:
            raise ValueError("Thời lượng buổi học phải là bội số của 15 phút")
        return v


class ClassCreate(ClassBase):
    model_config = {"extra": "ignore"}


class ClassUpdate(BaseModel):
    name: Optional[str] = None
    course_id: Optional[UUID4] = None
    teacher_id: Optional[UUID4] = None
    substitute_teacher_id: Optional[UUID4] = None
    ta_id: Optional[UUID4] = None
    room_id: Optional[UUID4] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    preferred_slots: Optional[Any] = None
    unavailable_slots: Optional[Any] = None
    max_students: Optional[int] = None
    current_students: Optional[int] = None
    fee_amount: Optional[Decimal] = None
    sessions_per_week: Optional[int] = None
    session_duration_minutes: Optional[int] = Field(None, ge=15, le=360)
    weekly_pattern: Optional[str] = None
    enforce_same_start_time: Optional[bool] = None
    eligible_teacher_ids: Optional[List[UUID4]] = None
    shared_student_group_id: Optional[str] = None
    is_online: Optional[bool] = None
    online_meeting_url: Optional[str] = None
    status: Optional[str] = None
    notes: Optional[str] = None

    model_config = {"extra": "ignore"}

    @field_validator("session_duration_minutes")
    @classmethod
    def validate_session_duration_multiple(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v % 15 != 0:
            raise ValueError("Thời lượng buổi học phải là bội số của 15 phút")
        return v

class ClassResponse(ClassBase):
    id: UUID4
    created_at: datetime
    updated_at: Optional[datetime] = None
    deleted_at: Optional[datetime] = None
    created_by: Optional[UUID4] = None
    updated_by: Optional[UUID4] = None

    # thêm các tên được yêu cầu
    course_name: Optional[str] = None
    course_session_duration_minutes: Optional[int] = None
    effective_session_duration_minutes: Optional[int] = None
    teacher_name: Optional[str] = None
    substitute_teacher_name: Optional[str] = None
    ta_name: Optional[str] = None
    room_name: Optional[str] = None
    effective_status: Optional[str] = None

    model_config = {
        "from_attributes": True
    }