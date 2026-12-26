from pydantic import BaseModel, UUID4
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
    weekly_pattern: Optional[str] = None
    enforce_same_start_time: bool = False
    eligible_teacher_ids: Optional[List[UUID4]] = None
    shared_student_group_id: Optional[str] = None
    is_online: bool = False
    online_meeting_url: Optional[str] = None
    status: str
    notes: Optional[str]

class ClassResponse(ClassBase):
    id: UUID4
    created_at: datetime
    updated_at: Optional[datetime] = None
    deleted_at: Optional[datetime] = None
    created_by: Optional[UUID4] = None
    updated_by: Optional[UUID4] = None

    # thêm các tên được yêu cầu
    course_name: Optional[str] = None
    teacher_name: Optional[str] = None
    substitute_teacher_name: Optional[str] = None
    ta_name: Optional[str] = None
    room_name: Optional[str] = None
    effective_status: Optional[str] = None

    model_config = {
        "from_attributes": True
    }