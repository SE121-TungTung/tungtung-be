from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from uuid import UUID
from typing import List, Optional

from app.core.database import get_db
from app.services.academic.attendance_service import attendance_service
from app.models.session_attendance import AbsenceRequestStatus
from app.schemas.academic.attendance import (
    BatchAttendanceRequest, AttendanceResponseItem,
    StudentCheckInRequest, StudentCheckInResponse,
    BatchNoteUpdateRequest, QRTokenResponse,
    GlobalQRCheckInRequest, SessionLifecycleResponse,
    StudentAttendanceStats, ClassAttendanceStats, AbsentAlertItem,
    CertificateEligibilityResponse,
    AttendanceConfigResponse, AttendanceConfigUpdate,
    AdminAttendanceOverrideRequest, AbsenceRequestCreate, AbsenceRequestReview,
    AbsenceRequestResponse, StudentMyAttendanceSummaryResponse,
    SessionFeedbackCreate, SessionFeedbackSummaryResponse,
    SessionJournalUpdate,
)
from app.models.user import UserRole
from app.core.route import ResponseWrapperRoute
from app.schemas.base_schema import ApiResponse
from app.core.exceptions import APIException
from app.dependencies import (
    get_current_user, get_current_active_user, get_current_admin_user,
    get_current_teacher_or_admin, require_any_role,
)


# ============================================================
# ROUTER 1: Session-scoped (/sessions/{session_id}/attendance)
# ============================================================
session_router = APIRouter(
    prefix="/sessions/{session_id}/attendance",
    tags=["Attendance"],
    route_class=ResponseWrapperRoute,
)


@session_router.get("", response_model=ApiResponse[List[AttendanceResponseItem]])
def get_attendance_sheet(
    session_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Lấy bảng điểm danh của buổi học."""
    res = attendance_service.get_session_attendance_sheet(db=db, session_id=session_id)
    return ApiResponse(success=True, data=res, message="Lấy bảng điểm danh thành công")


@session_router.put("", response_model=ApiResponse[dict])
def mark_attendance(
    session_id: UUID,
    payload: BatchAttendanceRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_teacher_or_admin),
):
    """
    Điểm danh hàng loạt.
    CHỈ cho phép khi session đang SCHEDULED hoặc IN_PROGRESS.
    """
    is_admin = current_user.role in (
        UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN
    )
    attendance_service.bulk_mark_attendance(
        db=db,
        session_id=session_id,
        data=payload,
        marker_id=current_user.id,
        is_admin=is_admin,
    )
    return ApiResponse(success=True, data={}, message="Điểm danh hàng loạt thành công")


@session_router.patch("/notes", response_model=ApiResponse[dict])
def update_attendance_notes(
    session_id: UUID,
    payload: BatchNoteUpdateRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_teacher_or_admin),
):
    """
    Cập nhật ghi chú lý do cho attendance records.
    Cho phép ở MỌI trạng thái session (kể cả COMPLETED).
    Chỉ cập nhật notes, KHÔNG thay đổi status.
    """
    attendance_service.update_attendance_notes(
        db=db,
        session_id=session_id,
        data=payload,
        marker_id=current_user.id,
    )
    return ApiResponse(success=True, data={}, message="Cập nhật ghi chú thành công")


@session_router.post("/start", response_model=ApiResponse[SessionLifecycleResponse])
def start_session(
    session_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_teacher_or_admin),
):
    """Bắt đầu buổi học (scheduled -> in_progress) và ghi nhận thời gian bắt đầu thực tế."""
    res = attendance_service.start_session(
        db=db,
        session_id=session_id,
        actor_id=current_user.id,
        actor_role=current_user.role,
    )
    return ApiResponse(success=True, data=res, message="Bắt đầu buổi học thành công")


@session_router.post("/complete", response_model=ApiResponse[SessionLifecycleResponse])
def complete_session(
    session_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_teacher_or_admin),
):
    """Hoàn thành buổi học (scheduled/in_progress -> completed) và ghi nhận thời gian kết thúc."""
    res = attendance_service.complete_session(
        db=db,
        session_id=session_id,
        actor_id=current_user.id,
        actor_role=current_user.role,
    )
    return ApiResponse(success=True, data=res, message="Hoàn thành buổi học thành công")


@session_router.post("/qr", response_model=ApiResponse[QRTokenResponse])
def generate_qr_token(
    session_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_teacher_or_admin),
):
    """Tạo/làm mới QR token cho buổi học. Chỉ giáo viên của buổi học hoặc Admin mới được tạo."""
    is_admin = current_user.role in (
        UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN
    )
    res = attendance_service.generate_qr_token(
        db=db,
        session_id=session_id,
        teacher_id=current_user.id,
        is_admin=is_admin,
    )
    return ApiResponse(success=True, data=res, message="Tạo QR token thành công")


@session_router.post("/self-check-in", response_model=ApiResponse[StudentCheckInResponse])
def student_self_check_in(
    session_id: UUID,
    payload: StudentCheckInRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """
    Học viên tự điểm danh (bằng session_id hoặc quét mã QR).
    """
    if current_user.role != UserRole.STUDENT:
        raise APIException(
            status_code=403,
            code="FORBIDDEN",
            message="Chỉ học viên mới có thể tự điểm danh",
        )

    result = attendance_service.process_student_self_check_in(
        db=db,
        student_id=current_user.id,
        session_id=payload.session_id or session_id,
        qr_token=payload.qr_token,
    )
    
    success = result.get("success", True)
    data_obj = StudentCheckInResponse(
        success=success,
        status=result.get("status"),
        check_in_time=result.get("check_in_time"),
        late_minutes=result.get("late_minutes") if result.get("late_minutes") is not None else 0,
        message=result.get("message", "")
    )
    
    return ApiResponse(
        success=success,
        data=data_obj,
        message=result.get("message", "")
    )


# ============================================================
# ROUTER 2: Class-scoped (/classes/{class_id}/attendance)
# ============================================================
class_router = APIRouter(
    prefix="/classes/{class_id}/attendance",
    tags=["Attendance"],
    route_class=ResponseWrapperRoute,
)


@class_router.get("/stats", response_model=ApiResponse[ClassAttendanceStats])
def get_class_attendance_stats(
    class_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_teacher_or_admin),
):
    """Thống kê tổng hợp điểm danh cho 1 lớp."""
    res = attendance_service.get_class_attendance_stats(db=db, class_id=class_id)
    return ApiResponse(success=True, data=res, message="Lấy thống kê điểm danh lớp thành công")


@class_router.get("/students", response_model=ApiResponse[List[StudentAttendanceStats]])
def get_student_attendance_stats(
    class_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_teacher_or_admin),
):
    """Thống kê điểm danh từng học viên trong 1 lớp."""
    res = attendance_service.get_student_attendance_stats(db=db, class_id=class_id)
    return ApiResponse(success=True, data=res, message="Lấy thống kê điểm danh học viên thành công")


# ============================================================
# ROUTER 3: Global attendance (/attendance)
# ============================================================
global_router = APIRouter(
    prefix="/attendance",
    tags=["Attendance"],
    route_class=ResponseWrapperRoute,
)


@global_router.post("/qr-check-in", response_model=ApiResponse[StudentCheckInResponse])
def student_global_qr_check_in(
    payload: GlobalQRCheckInRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Học viên tự điểm danh toàn cục chỉ bằng qr_token (không cần biết session_id)."""
    if current_user.role != UserRole.STUDENT:
        raise APIException(
            status_code=403,
            code="FORBIDDEN",
            message="Chỉ học viên mới có thể tự điểm danh",
        )
    result = attendance_service.process_student_self_check_in(
        db=db,
        student_id=current_user.id,
        qr_token=payload.qr_token,
    )
    success = result.get("success", True)
    data_obj = StudentCheckInResponse(
        success=success,
        status=result.get("status"),
        check_in_time=result.get("check_in_time"),
        late_minutes=result.get("late_minutes") if result.get("late_minutes") is not None else 0,
        message=result.get("message", ""),
    )
    return ApiResponse(success=success, data=data_obj, message=result.get("message", ""))


@global_router.post("/auto-close-sessions", response_model=ApiResponse[dict])
def auto_close_expired_sessions(
    grace_minutes: int = Query(30, ge=0, le=240),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin_user),
):
    """Đóng tự động các buổi học đã quá giờ kết thúc + grace_minutes. Chỉ Admin."""
    closed_count = attendance_service.auto_close_expired_sessions(db, grace_minutes=grace_minutes)
    return ApiResponse(
        success=True,
        data={"closed_count": closed_count},
        message=f"Đã tự động hoàn thành {closed_count} buổi học",
    )


@global_router.get("/alerts", response_model=ApiResponse[List[AbsentAlertItem]])
def get_absent_alerts(
    class_id: Optional[UUID] = Query(None, description="Lọc theo lớp (tuỳ chọn)"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin_user),
):
    """Danh sách học viên vắng nhiều. Chỉ Admin."""
    res = attendance_service.get_absent_alerts(db=db, class_id=class_id)
    return ApiResponse(success=True, data=res, message="Lấy cảnh báo vắng mặt thành công")


@global_router.get("/config", response_model=ApiResponse[AttendanceConfigResponse])
def get_attendance_config(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Lấy cấu hình điểm danh."""
    res = attendance_service.get_attendance_config(db=db)
    return ApiResponse(success=True, data=res, message="Lấy cấu hình điểm danh thành công")


@global_router.put("/config", response_model=ApiResponse[AttendanceConfigResponse])
def update_attendance_config(
    payload: AttendanceConfigUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin_user),
):
    """Cập nhật cấu hình điểm danh. Chỉ Admin."""
    res = attendance_service.update_attendance_config(db=db, data=payload)
    return ApiResponse(success=True, data=res, message="Cập nhật cấu hình điểm danh thành công")


# ============================================================
# ROUTER 4: Enrollment-scoped (/enrollments/{enrollment_id})
# ============================================================
enrollment_router = APIRouter(
    prefix="/enrollments/{enrollment_id}",
    tags=["Attendance"],
    route_class=ResponseWrapperRoute,
)


@enrollment_router.get(
    "/certificate-eligibility",
    response_model=ApiResponse[CertificateEligibilityResponse],
)
def check_certificate_eligibility(
    enrollment_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """
    Kiểm tra học viên có đủ điều kiện nhận chứng chỉ ảo không.
    Student chỉ xem được của mình. Teacher/Admin xem được tất cả.
    """
    # Permission check: student chỉ xem enrollment của mình
    if current_user.role == UserRole.STUDENT:
        from app.models.academic import ClassEnrollment
        enrollment = db.query(ClassEnrollment).filter(
            ClassEnrollment.id == enrollment_id
        ).first()
        if not enrollment or enrollment.student_id != current_user.id:
            raise APIException(
                status_code=403,
                code="FORBIDDEN",
                message="Bạn không có quyền xem thông tin này",
            )

    res = attendance_service.check_certificate_eligibility(
        db=db, enrollment_id=enrollment_id
    )
    return ApiResponse(success=True, data=res, message="Kiểm tra điều kiện nhận chứng chỉ thành công")


@class_router.get("/certificate-eligibility", response_model=ApiResponse[List[CertificateEligibilityResponse]])
def get_class_certificate_eligibility(
    class_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_teacher_or_admin),
):
    """Lấy danh sách điều kiện nhận chứng chỉ của tất cả học viên trong lớp."""
    from app.models.academic import Class, ClassEnrollment
    clazz = db.query(Class).filter(Class.id == class_id).first()
    if not clazz:
        raise APIException(
            status_code=404,
            code="CLASS_NOT_FOUND",
            message="Không tìm thấy lớp học",
        )
        
    enrollments = db.query(ClassEnrollment).filter(
        ClassEnrollment.class_id == class_id
    ).all()
    
    res = []
    for enroll in enrollments:
        eligibility = attendance_service.check_certificate_eligibility(db, enroll.id)
        res.append(eligibility)
        
    return ApiResponse(success=True, data=res, message="Kiểm tra điều kiện nhận chứng chỉ cả lớp thành công")


@session_router.patch("/admin-override", response_model=ApiResponse[dict])
def admin_override_attendance(
    session_id: UUID,
    payload: AdminAttendanceOverrideRequest,
    db: Session = Depends(get_db),
    current_user=Depends(require_any_role(UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN)),
):
    """Admin chỉnh sửa điểm danh sau buổi học (bắt buộc lý do, ghi audit log, khóa khi lương đã chốt)."""
    res = attendance_service.admin_override_attendance(
        db=db, session_id=session_id, data=payload, admin_id=current_user.id
    )
    return ApiResponse(success=True, data=res, message="Đã điều chỉnh điểm danh và ghi nhật ký")


@session_router.patch("/journal", response_model=ApiResponse[dict])
def update_session_journal(
    session_id: UUID,
    payload: SessionJournalUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_teacher_or_admin),
):
    """Cập nhật nhật ký buổi học (tóm tắt bài giảng & bài tập về nhà)."""
    res = attendance_service.update_session_journal(
        db=db, session_id=session_id, actor=current_user, data=payload
    )
    return ApiResponse(success=True, data=res, message="Đã cập nhật nhật ký buổi học")


@session_router.post("/feedback", response_model=ApiResponse[dict])
def submit_session_feedback(
    session_id: UUID,
    payload: SessionFeedbackCreate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Học viên đánh giá buổi học đã hoàn thành (1-5 sao + nhận xét)."""
    res = attendance_service.submit_session_feedback(
        db=db, session_id=session_id, student_id=current_user.id, data=payload
    )
    return ApiResponse(success=True, data=res, message="Cảm ơn bạn đã đánh giá buổi học")


@session_router.get("/feedback/summary", response_model=ApiResponse[SessionFeedbackSummaryResponse])
def get_session_feedback_summary(
    session_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Tổng hợp đánh giá buổi học (ẩn danh học viên đối với giáo viên)."""
    res = attendance_service.get_session_feedback_summary(
        db=db, session_id=session_id, current_user=current_user
    )
    return ApiResponse(success=True, data=res, message="Lấy tổng hợp đánh giá thành công")


@class_router.get("/my-summary", response_model=ApiResponse[StudentMyAttendanceSummaryResponse])
def get_my_class_attendance_summary(
    class_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Thống kê chuyên cần cá nhân của học viên trong lớp học."""
    res = attendance_service.get_student_class_summary(
        db=db, class_id=class_id, student_id=current_user.id
    )
    return ApiResponse(success=True, data=res, message="Lấy thống kê chuyên cần cá nhân thành công")


@global_router.post("/absence-requests", response_model=ApiResponse[AbsenceRequestResponse])
def create_absence_request(
    payload: AbsenceRequestCreate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Học viên gửi đơn xin nghỉ phép cho buổi học sắp diễn ra."""
    res = attendance_service.create_absence_request(
        db=db, student_id=current_user.id, data=payload
    )
    return ApiResponse(success=True, data=res, message="Đã gửi đơn xin nghỉ phép")


@global_router.get("/absence-requests", response_model=ApiResponse[List[AbsenceRequestResponse]])
def list_absence_requests(
    class_id: Optional[UUID] = Query(None),
    status: Optional[AbsenceRequestStatus] = Query(None),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Danh sách đơn xin nghỉ phép theo quyền người dùng."""
    res = attendance_service.list_absence_requests(
        db=db, current_user=current_user, class_id=class_id, status=status
    )
    return ApiResponse(success=True, data=res, message="Lấy danh sách đơn xin nghỉ phép thành công")


@global_router.post("/absence-requests/{request_id}/review", response_model=ApiResponse[AbsenceRequestResponse])
def review_absence_request(
    request_id: UUID,
    payload: AbsenceRequestReview,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_teacher_or_admin),
):
    """Giáo viên/Admin duyệt hoặc từ chối đơn xin nghỉ phép (duyệt sẽ tự động ghi EXCUSED)."""
    res = attendance_service.review_absence_request(
        db=db, request_id=request_id, reviewer=current_user, data=payload
    )
    return ApiResponse(success=True, data=res, message="Đã xử lý đơn xin nghỉ phép")



# ============================================================
# COMBINED ROUTER (include tất cả vào 1 router export)
# ============================================================
router = APIRouter()
router.include_router(session_router)
router.include_router(class_router)
router.include_router(global_router)
router.include_router(enrollment_router)