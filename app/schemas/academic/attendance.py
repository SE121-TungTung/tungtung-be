from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field, model_validator
from uuid import UUID
from datetime import date, datetime, time
from app.models.session_attendance import AttendanceStatus, AbsenceRequestStatus


# ============================================================
# EXISTING SCHEMAS (giữ nguyên / sửa nhẹ)
# ============================================================

class AttendanceUpdateItem(BaseModel):
    student_id: UUID
    status: AttendanceStatus
    notes: Optional[str] = None
    late_minutes: int = 0
    check_in_time: Optional[datetime] = None

class BatchAttendanceRequest(BaseModel):
    items: List[AttendanceUpdateItem]
    mark_completed: bool = False

class AttendanceResponseItem(BaseModel):
    student_id: UUID
    student_name: str
    student_code: Optional[str] = None
    avatar_url: Optional[str] = None
    status: AttendanceStatus
    late_minutes: int = 0
    notes: Optional[str] = None
    check_in_time: Optional[datetime] = None

    model_config = {
        "from_attributes": True
    }


# ============================================================
# SELF CHECK-IN (Sửa: hỗ trợ QR token)
# ============================================================

class StudentCheckInRequest(BaseModel):
    session_id: Optional[UUID] = None
    qr_token: Optional[str] = None

    @model_validator(mode="after")
    def validate_at_least_one(self):
        if not self.session_id and not self.qr_token:
            raise ValueError("Phải cung cấp ít nhất session_id hoặc qr_token")
        return self

class StudentCheckInResponse(BaseModel):
    success: bool
    status: AttendanceStatus
    check_in_time: Optional[datetime] = None
    late_minutes: int = 0
    message: str


# ============================================================
# NOTES UPDATE (sau tiết học)
# ============================================================

class AttendanceNoteUpdate(BaseModel):
    """Cập nhật ghi chú cho 1 học viên (chỉ notes, không đổi status)"""
    student_id: UUID
    notes: str

class BatchNoteUpdateRequest(BaseModel):
    items: List[AttendanceNoteUpdate]


# ============================================================
# QR CODE
# ============================================================

class QRTokenResponse(BaseModel):
    session_id: UUID
    qr_token: str
    expires_at: datetime
    qr_svg_data_uri: Optional[str] = None
    session_status: Optional[str] = None


class GlobalQRCheckInRequest(BaseModel):
    qr_token: str


class SessionLifecycleResponse(BaseModel):
    session_id: UUID
    status: str
    actual_start_time: Optional[datetime] = None
    actual_end_time: Optional[datetime] = None
    attendance_taken: bool = False


# ============================================================
# THỐNG KÊ & BÁO CÁO
# ============================================================

class StudentAttendanceStats(BaseModel):
    """Thống kê điểm danh theo từng học viên trong 1 lớp"""
    student_id: UUID
    student_name: str
    total_sessions: int
    present_count: int
    absent_count: int
    late_count: int
    excused_count: int
    attendance_rate: float            # (PRESENT+LATE) / (PRESENT+LATE+ABSENT) * 100
    is_certificate_eligible: bool     # rate >= threshold (EXCUSED tính là attended)

    model_config = {"from_attributes": True}

class ClassAttendanceStats(BaseModel):
    """Thống kê điểm danh tổng hợp cho 1 lớp"""
    class_id: UUID
    class_name: str
    total_sessions_held: int
    average_attendance_rate: float
    students_below_threshold: int
    total_students: int

    model_config = {"from_attributes": True}

class AbsentAlertItem(BaseModel):
    """Cảnh báo học viên vắng nhiều"""
    student_id: UUID
    student_name: str
    class_id: UUID
    class_name: str
    absent_count: int
    attendance_rate: float

    model_config = {"from_attributes": True}


# ============================================================
# CERTIFICATE ELIGIBILITY
# ============================================================

class CertificateEligibilityResponse(BaseModel):
    enrollment_id: UUID
    student_id: UUID
    student_name: str
    class_name: str
    attendance_rate: float          # Rate dùng cho certificate (EXCUSED = attended)
    min_rate_required: float
    final_grade: Optional[float] = None
    min_grade_required: float = 7.0
    is_eligible: bool
    certificate_code: Optional[str] = None
    certificate_url: Optional[str] = None
    is_issued: bool = False

    model_config = {"from_attributes": True}


# ============================================================
# ATTENDANCE CONFIG
# ============================================================

class AttendanceConfigResponse(BaseModel):
    min_rate_percent: float
    grace_period_min: int
    early_checkin_min: int
    alert_absence_count: int

class AttendanceConfigUpdate(BaseModel):
    min_rate_percent: Optional[float] = None
    grace_period_min: Optional[int] = None
    early_checkin_min: Optional[int] = None
    alert_absence_count: Optional[int] = None


# ============================================================
# P2: ADMIN OVERRIDE, ABSENCE REQUESTS, FEEDBACK, JOURNAL
# ============================================================

class AdminAttendanceOverrideRequest(BaseModel):
    student_id: UUID
    status: AttendanceStatus
    reason: str = Field(..., min_length=5, max_length=500)
    notes: Optional[str] = None


class AbsenceRequestCreate(BaseModel):
    session_id: UUID
    reason: str = Field(..., min_length=5, max_length=500)


class AbsenceRequestReview(BaseModel):
    action: Literal["approve", "reject"]
    review_note: Optional[str] = Field(None, max_length=500)


class AbsenceRequestResponse(BaseModel):
    id: UUID
    student_id: UUID
    student_name: Optional[str] = None
    session_id: UUID
    session_date: Optional[date] = None
    start_time: Optional[time] = None
    end_time: Optional[time] = None
    class_id: UUID
    class_name: Optional[str] = None
    reason: str
    status: AbsenceRequestStatus
    reviewed_by: Optional[UUID] = None
    reviewed_at: Optional[datetime] = None
    review_note: Optional[str] = None
    created_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class StudentMyAttendanceSummaryResponse(BaseModel):
    class_id: UUID
    class_name: str
    total_sessions: int
    marked_sessions: int
    present_count: int
    late_count: int
    absent_count: int
    excused_count: int
    attendance_rate: float
    min_required_rate: float
    alert_absence_count: int
    remaining_allowed_absences: int
    certificate_eligible: bool


class SessionFeedbackCreate(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    comment: Optional[str] = Field(None, max_length=1000)


class SessionFeedbackCommentItem(BaseModel):
    id: UUID
    student_name: str
    rating: int
    comment: Optional[str] = None
    created_at: Optional[datetime] = None


class SessionFeedbackSummaryResponse(BaseModel):
    session_id: UUID
    average_rating: Optional[float] = None
    total_responses: int = 0
    distribution: Dict[int, int] = Field(default_factory=dict)
    my_feedback: Optional[Dict] = None
    comments: List[SessionFeedbackCommentItem] = Field(default_factory=list)


class SessionJournalUpdate(BaseModel):
    lesson_summary: Optional[str] = Field(None, max_length=4000)
    homework_assigned: Optional[str] = Field(None, max_length=4000)