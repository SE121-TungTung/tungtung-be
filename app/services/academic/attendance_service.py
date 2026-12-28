import base64
import secrets
from typing import List, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session
from sqlalchemy import and_, func, case
from uuid import UUID
from datetime import date, datetime, time, timedelta, timezone
from fastapi import HTTPException
from reportlab.graphics import renderSVG
from reportlab.graphics.barcode import qr as rl_qr
from reportlab.graphics.shapes import Drawing

from app.models.session_attendance import (
    ClassSession, AttendanceRecord, AttendanceStatus, SessionStatus,
    AbsenceRequest, AbsenceRequestStatus, SessionFeedback,
)
from app.models.academic import Class, ClassEnrollment, EnrollmentStatus
from app.models.user import User, UserRole
from app.schemas.academic.attendance import (
    AttendanceResponseItem, BatchAttendanceRequest,
    BatchNoteUpdateRequest, QRTokenResponse,
    SessionLifecycleResponse,
    StudentAttendanceStats, ClassAttendanceStats, AbsentAlertItem,
    CertificateEligibilityResponse, AttendanceConfigResponse, AttendanceConfigUpdate,
    AdminAttendanceOverrideRequest, AbsenceRequestCreate, AbsenceRequestReview,
    AbsenceRequestResponse, StudentMyAttendanceSummaryResponse,
    SessionFeedbackCreate, SessionFeedbackSummaryResponse,
    SessionFeedbackCommentItem, SessionJournalUpdate,
)
from app.core.exceptions import APIException
from app.services.system.audit_log_service import audit_service
from app.services.system.system_setting_service import system_setting_service
from app.models.audit_log import AuditAction

APP_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
ADMIN_ROLES = (UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _session_dt(session_date: date, session_time: time) -> datetime:
    """Combine session date + local wall-clock time in Vietnam timezone."""
    return datetime.combine(session_date, session_time, tzinfo=APP_TZ)


def _render_qr_svg_data_uri(token: str, size: int = 240) -> str:
    """Generate a local SVG QR code as a base64 data URI (zero external API dependency)."""
    widget = rl_qr.QrCodeWidget(token)
    bounds = widget.getBounds()
    width = max(bounds[2] - bounds[0], 1)
    height = max(bounds[3] - bounds[1], 1)
    drawing = Drawing(size, size, transform=[size / width, 0, 0, size / height, 0, 0])
    drawing.add(widget)
    svg_str = renderSVG.drawToString(drawing)
    if isinstance(svg_str, str):
        svg_bytes = svg_str.encode("utf-8")
    else:
        svg_bytes = svg_str
    encoded = base64.b64encode(svg_bytes).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"

# ============================================================
# CONFIG KEYS (convention: attendance.*)
# ============================================================
CONFIG_MIN_RATE        = "attendance.min_rate_percent"
CONFIG_GRACE_PERIOD    = "attendance.grace_period_min"
CONFIG_EARLY_CHECKIN   = "attendance.early_checkin_min"
CONFIG_ALERT_ABSENCE   = "attendance.alert_absence_count"

# Defaults (dùng khi chưa có trong DB)
DEFAULT_MIN_RATE       = 80.0
DEFAULT_GRACE_PERIOD   = 5
DEFAULT_EARLY_CHECKIN  = 15
DEFAULT_ALERT_ABSENCE  = 3


class AttendanceService:

    # ==========================================================
    # HELPERS — Load config
    # ==========================================================

    def _get_config(self, db: Session) -> dict:
        """Load attendance config từ SystemSetting."""
        return {
            "min_rate_percent": system_setting_service.get_setting_float(
                db, CONFIG_MIN_RATE, DEFAULT_MIN_RATE
            ),
            "grace_period_min": system_setting_service.get_setting_int(
                db, CONFIG_GRACE_PERIOD, DEFAULT_GRACE_PERIOD
            ),
            "early_checkin_min": system_setting_service.get_setting_int(
                db, CONFIG_EARLY_CHECKIN, DEFAULT_EARLY_CHECKIN
            ),
            "alert_absence_count": system_setting_service.get_setting_int(
                db, CONFIG_ALERT_ABSENCE, DEFAULT_ALERT_ABSENCE
            ),
        }

    def _get_session_or_404(self, db: Session, session_id: UUID) -> ClassSession:
        session = db.query(ClassSession).filter(ClassSession.id == session_id).first()
        if not session:
            raise APIException(
                status_code=404,
                code="SESSION_NOT_FOUND",
                message="Không tìm thấy buổi học",
            )
        return session

    def _ensure_session_actor(
        self, session: ClassSession, actor_id: UUID, actor_role: Optional[UserRole] = None, is_admin: bool = False
    ) -> None:
        if is_admin or actor_role in ADMIN_ROLES:
            return
        if session.teacher_id != actor_id and session.substitute_teacher_id != actor_id:
            raise APIException(
                status_code=403,
                code="FORBIDDEN",
                message="Bạn không phải giáo viên phụ trách buổi học này",
            )

    def _ensure_payroll_unlocked(self, db: Session, session: ClassSession) -> None:
        """Block attendance edits when teacher/substitute salary for the session month is APPROVED/PAID."""
        session_date = getattr(session, "session_date", None)
        if not session_date:
            return
        teacher_ids = [
            tid
            for tid in (
                getattr(session, "teacher_id", None),
                getattr(session, "substitute_teacher_id", None),
            )
            if tid
        ]
        if not teacher_ids:
            return
        from app.models.kpi import Salary, SalaryStatus

        period_str = session_date.strftime("%Y-%m")
        locked = (
            db.query(Salary)
            .filter(
                Salary.period == period_str,
                Salary.teacher_id.in_(teacher_ids),
                Salary.status.in_([SalaryStatus.APPROVED, SalaryStatus.PAID]),
            )
            .first()
        )
        if locked is not None and getattr(locked, "status", None) in (
            SalaryStatus.APPROVED,
            SalaryStatus.PAID,
        ):
            raise APIException(
                status_code=400,
                code="PAYROLL_LOCKED",
                message=f"Bảng lương tháng {period_str} của buổi học này đã được duyệt/thanh toán, không thể thay đổi điểm danh.",
            )

    def _ensure_within_open_window(
        self,
        db: Session,
        session: ClassSession,
        *,
        is_admin: bool = False,
        require_started: bool = False,
    ) -> None:
        """Enforce attendance.early_checkin_min window for non-admin actors."""
        if is_admin:
            return
        s_date = getattr(session, "session_date", None)
        s_time = getattr(session, "start_time", None)
        if not s_date or not s_time:
            return

        early_min = self._get_config(db)["early_checkin_min"]
        now_local = _now_utc().astimezone(APP_TZ)
        start_local = _session_dt(s_date, s_time)
        earliest_open = start_local - timedelta(minutes=early_min)

        if require_started:
            if (
                (session.status == SessionStatus.SCHEDULED and now_local < start_local)
                or now_local < earliest_open
            ):
                raise APIException(
                    status_code=400,
                    code="SESSION_NOT_STARTED_YET",
                    message=(
                        "Buổi học chưa bắt đầu, chưa thể đánh dấu hoàn thành "
                        f"(bắt đầu lúc {start_local.strftime('%H:%M')} ngày {start_local.strftime('%d/%m/%Y')})."
                    ),
                )
            return

        if now_local < earliest_open:
            raise APIException(
                status_code=400,
                code="SESSION_NOT_OPEN_YET",
                message=(
                    f"Chưa đến giờ mở lớp. Bạn có thể bắt đầu và mở điểm danh trước giờ học "
                    f"{early_min} phút (từ {earliest_open.strftime('%H:%M')} ngày {earliest_open.strftime('%d/%m/%Y')})."
                ),
            )

    # ==========================================================
    # 0. SESSION LIFECYCLE (start / complete / auto-close)
    # ==========================================================

    def start_session(
        self,
        db: Session,
        session_id: UUID,
        actor_id: UUID,
        actor_role: Optional[UserRole] = None,
    ) -> SessionLifecycleResponse:
        """Transition a SCHEDULED session to IN_PROGRESS and record actual_start_time."""
        session = self._get_session_or_404(db, session_id)
        self._ensure_session_actor(session, actor_id, actor_role=actor_role)

        if session.status == SessionStatus.IN_PROGRESS:
            return SessionLifecycleResponse(
                session_id=session.id,
                status=session.status.value,
                actual_start_time=session.actual_start_time,
                actual_end_time=session.actual_end_time,
                attendance_taken=bool(session.attendance_taken),
            )

        if session.status != SessionStatus.SCHEDULED:
            raise APIException(
                status_code=400,
                code="INVALID_SESSION_STATUS",
                message="Chỉ có thể bắt đầu buổi học đang ở trạng thái chưa diễn ra (scheduled).",
            )

        self._ensure_within_open_window(
            db,
            session,
            is_admin=(actor_role in ADMIN_ROLES),
            require_started=False,
        )

        now_utc = _now_utc()
        old_status = session.status.value
        session.status = SessionStatus.IN_PROGRESS
        if session.actual_start_time is None:
            session.actual_start_time = now_utc

        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="class_sessions",
            record_id=session.id,
            user_id=actor_id,
            old_values={"status": old_status},
            new_values={
                "status": SessionStatus.IN_PROGRESS.value,
                "actual_start_time": session.actual_start_time.isoformat(),
            },
        )
        db.commit()
        db.refresh(session)
        return SessionLifecycleResponse(
            session_id=session.id,
            status=session.status.value,
            actual_start_time=session.actual_start_time,
            actual_end_time=session.actual_end_time,
            attendance_taken=bool(session.attendance_taken),
        )

    def complete_session(
        self,
        db: Session,
        session_id: UUID,
        actor_id: UUID,
        actor_role: Optional[UserRole] = None,
    ) -> SessionLifecycleResponse:
        """Transition a SCHEDULED/IN_PROGRESS session to COMPLETED and record actual_end_time."""
        session = self._get_session_or_404(db, session_id)
        self._ensure_session_actor(session, actor_id, actor_role=actor_role)

        if session.status == SessionStatus.COMPLETED:
            return SessionLifecycleResponse(
                session_id=session.id,
                status=session.status.value,
                actual_start_time=session.actual_start_time,
                actual_end_time=session.actual_end_time,
                attendance_taken=bool(session.attendance_taken),
            )

        if session.status not in (SessionStatus.SCHEDULED, SessionStatus.IN_PROGRESS):
            raise APIException(
                status_code=400,
                code="INVALID_SESSION_STATUS",
                message="Không thể hoàn thành buổi học đã hủy hoặc tạm hoãn.",
            )

        self._ensure_within_open_window(
            db,
            session,
            is_admin=(actor_role in ADMIN_ROLES),
            require_started=True,
        )

        now_utc = _now_utc()
        old_status = session.status.value
        if session.actual_start_time is None:
            session.actual_start_time = _session_dt(session.session_date, session.start_time).astimezone(timezone.utc)
        session.status = SessionStatus.COMPLETED
        session.actual_end_time = now_utc

        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="class_sessions",
            record_id=session.id,
            user_id=actor_id,
            old_values={"status": old_status},
            new_values={
                "status": SessionStatus.COMPLETED.value,
                "actual_end_time": session.actual_end_time.isoformat(),
            },
        )
        db.commit()
        db.refresh(session)

        try:
            self.update_enrollment_attendance_rate(db, session.class_id)
        except Exception as e:
            print(f"Error updating enrollment attendance rate on complete: {e}")

        return SessionLifecycleResponse(
            session_id=session.id,
            status=session.status.value,
            actual_start_time=session.actual_start_time,
            actual_end_time=session.actual_end_time,
            attendance_taken=bool(session.attendance_taken),
        )

    def auto_close_expired_sessions(self, db: Session, grace_minutes: int = 30) -> int:
        """Automatically close sessions past end_time + grace_minutes."""
        now_local = _now_utc().astimezone(APP_TZ)
        candidates = (
            db.query(ClassSession)
            .filter(
                ClassSession.status.in_([SessionStatus.SCHEDULED, SessionStatus.IN_PROGRESS]),
                ClassSession.deleted_at.is_(None),
            )
            .all()
        )
        closed_count = 0
        for session in candidates:
            end_local = _session_dt(session.session_date, session.end_time)
            if now_local <= end_local + timedelta(minutes=grace_minutes):
                continue
            # Auto-close if active, attendance was taken, or session date is strictly in the past
            if (
                session.status == SessionStatus.IN_PROGRESS
                or bool(session.attendance_taken)
                or session.session_date < now_local.date()
            ):
                if session.actual_start_time is None:
                    session.actual_start_time = _session_dt(session.session_date, session.start_time).astimezone(timezone.utc)
                session.status = SessionStatus.COMPLETED
                session.actual_end_time = end_local.astimezone(timezone.utc)
                closed_count += 1
        if closed_count > 0:
            db.commit()
        return closed_count

    # ==========================================================
    # 1. GET ATTENDANCE SHEET
    # ==========================================================

    def get_session_attendance_sheet(
        self, db: Session, session_id: UUID
    ) -> List[AttendanceResponseItem]:

        session = self._get_session_or_404(db, session_id)

        results = (
            db.query(
                User.id.label("student_id"),
                User.first_name,
                User.last_name,
                User.avatar_url,
                AttendanceRecord.status,
                AttendanceRecord.late_minutes,
                AttendanceRecord.notes,
                AttendanceRecord.check_in_time,
            )
            .join(ClassEnrollment, ClassEnrollment.student_id == User.id)
            .outerjoin(
                AttendanceRecord,
                and_(
                    AttendanceRecord.student_id == User.id,
                    AttendanceRecord.session_id == session_id,
                ),
            )
            .filter(
                ClassEnrollment.class_id == session.class_id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
            )
            .order_by(User.first_name)
            .all()
        )

        attendance_list = []
        for row in results:
            final_status = row.status if row.status else AttendanceStatus.PRESENT
            full_name = f"{row.first_name} {row.last_name}".strip()

            attendance_list.append(
                AttendanceResponseItem(
                    student_id=row.student_id,
                    student_name=full_name,
                    avatar_url=row.avatar_url,
                    status=final_status,
                    late_minutes=row.late_minutes or 0,
                    notes=row.notes,
                    check_in_time=row.check_in_time,
                )
            )

        return attendance_list

    # ==========================================================
    # 2. BULK MARK ATTENDANCE (có time restriction)
    # ==========================================================

    def bulk_mark_attendance(
        self,
        db: Session,
        session_id: UUID,
        data: BatchAttendanceRequest,
        marker_id: UUID,
        is_admin: bool = False,
    ):
        """
        Lưu hoặc Cập nhật điểm danh (Batch Upsert).
        CHỈ cho phép khi session đang SCHEDULED hoặc IN_PROGRESS.
        """
        session = self._get_session_or_404(db, session_id)

        # ✅ Time restriction: chỉ điểm danh trong tiết học
        if session.status not in (SessionStatus.SCHEDULED, SessionStatus.IN_PROGRESS):
            raise APIException(
                status_code=400,
                code="SESSION_NOT_ACTIVE",
                message="Chỉ có thể điểm danh khi tiết học đang diễn ra hoặc chưa bắt đầu. "
                        "Sau khi kết thúc, chỉ có thể cập nhật ghi chú.",
            )
        self._ensure_within_open_window(
            db, session, is_admin=is_admin, require_started=False
        )
        self._ensure_payroll_unlocked(db, session)

        now_utc = _now_utc()
        now_local = now_utc.astimezone(APP_TZ)
        session_start_local = _session_dt(session.session_date, session.start_time)

        for item in data.items:
            record = (
                db.query(AttendanceRecord)
                .filter(
                    AttendanceRecord.session_id == session_id,
                    AttendanceRecord.student_id == item.student_id,
                )
                .first()
            )

            late_min = item.late_minutes
            if item.status == AttendanceStatus.LATE and late_min == 0:
                late_min = max(0, int((now_local - session_start_local).total_seconds() // 60))

            if record:
                record.status = item.status
                record.notes = item.notes
                record.late_minutes = late_min
                record.marked_by = marker_id
                record.check_in_time = item.check_in_time or now_utc
            else:
                new_record = AttendanceRecord(
                    session_id=session_id,
                    student_id=item.student_id,
                    status=item.status,
                    marked_by=marker_id,
                    late_minutes=late_min,
                    notes=item.notes,
                    check_in_time=item.check_in_time or now_utc,
                )
                db.add(new_record)

        old_status = session.status.value
        old_taken = bool(session.attendance_taken)
        session.attendance_taken = True
        if session.status == SessionStatus.SCHEDULED and session.actual_start_time is None:
            session.actual_start_time = now_utc

        if data.mark_completed:
            session.status = SessionStatus.COMPLETED
            session.actual_end_time = now_utc
        elif session.status == SessionStatus.SCHEDULED:
            session.status = SessionStatus.IN_PROGRESS

        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="class_sessions",
            record_id=session.id,
            user_id=marker_id,
            old_values={"attendance_taken": old_taken, "status": old_status},
            new_values={
                "attendance_taken": True,
                "status": session.status.value,
                "records_count": len(data.items),
                "mark_completed": data.mark_completed,
            },
        )

        db.commit()
        try:
            from app.models.streak import StreakActivityType
            from app.services.streak import streak_service
            for item in data.items:
                if item.status in (AttendanceStatus.PRESENT, AttendanceStatus.LATE):
                    streak_service.record_activity(
                        db=db,
                        user_id=item.student_id,
                        activity_type=StreakActivityType.CLASS_ATTENDANCE,
                        activity_date=session.session_date,
                        ref_id=str(session.id),
                        xp=30,
                    )
                else:
                    streak_service.revoke_activity(
                        db=db,
                        user_id=item.student_id,
                        activity_type=StreakActivityType.CLASS_ATTENDANCE,
                        activity_date=session.session_date,
                        ref_id=str(session.id),
                    )
        except Exception as e:
            print(f"Error syncing system streak on bulk attendance: {e}")
        try:
            self.update_enrollment_attendance_rate(db, session.class_id)
        except Exception as e:
            print(f"Error updating enrollment attendance rate: {e}")
        try:
            self._emit_absent_threshold_alerts(db, session, data.items)
        except Exception as e:
            print(f"Error emitting absent threshold alerts: {e}")
        return {"message": "Điểm danh thành công"}

    # ==========================================================
    # 3. UPDATE NOTES (sau tiết học)
    # ==========================================================

    def update_attendance_notes(
        self,
        db: Session,
        session_id: UUID,
        data: BatchNoteUpdateRequest,
        marker_id: UUID,
    ):
        """
        Cập nhật ghi chú lý do cho attendance records.
        Cho phép ở MỌI trạng thái session (kể cả COMPLETED).
        Chỉ cập nhật notes, KHÔNG thay đổi status.
        """
        self._get_session_or_404(db, session_id)

        updated_count = 0
        for item in data.items:
            record = (
                db.query(AttendanceRecord)
                .filter(
                    AttendanceRecord.session_id == session_id,
                    AttendanceRecord.student_id == item.student_id,
                )
                .first()
            )

            if record:
                record.notes = item.notes
                record.marked_by = marker_id
                updated_count += 1

        db.commit()
        return {
            "message": f"Đã cập nhật ghi chú cho {updated_count} học viên",
            "updated_count": updated_count,
        }

    # ==========================================================
    # 4. QR TOKEN
    # ==========================================================

    def generate_qr_token(
        self,
        db: Session,
        session_id: UUID,
        teacher_id: UUID,
        is_admin: bool = False,
    ) -> QRTokenResponse:
        """Tạo/làm mới QR token cục bộ (SVG) cho session để học viên tự điểm danh."""
        session = self._get_session_or_404(db, session_id)
        self._ensure_session_actor(session, teacher_id, is_admin=is_admin)

        # Validate: session phải đang hoạt động
        if session.status not in (SessionStatus.SCHEDULED, SessionStatus.IN_PROGRESS):
            raise APIException(
                status_code=400,
                code="SESSION_NOT_ACTIVE",
                message="Chỉ có thể tạo QR khi tiết học chưa kết thúc",
            )

        now_utc = _now_utc()
        now_local = now_utc.astimezone(APP_TZ)
        session_end_local = _session_dt(session.session_date, session.end_time)
        if now_local > session_end_local:
            raise APIException(
                status_code=400,
                code="SESSION_ENDED",
                message="Buổi học đã quá giờ kết thúc, không thể tạo mã QR.",
            )

        self._ensure_within_open_window(
            db, session, is_admin=is_admin, require_started=False
        )

        # 32 bytes -> 43 URL-safe chars (fits safely inside String(64))
        token = secrets.token_urlsafe(32)
        expires_at = session_end_local.astimezone(timezone.utc)

        old_status = session.status.value
        session.qr_token = token
        session.qr_expires_at = expires_at
        if session.status == SessionStatus.SCHEDULED:
            session.status = SessionStatus.IN_PROGRESS
        if session.actual_start_time is None:
            session.actual_start_time = now_utc

        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="class_sessions",
            record_id=session.id,
            user_id=teacher_id,
            old_values={"status": old_status},
            new_values={
                "event": "generate_qr_token",
                "status": session.status.value,
                "qr_expires_at": expires_at.isoformat(),
            },
        )
        db.commit()

        return QRTokenResponse(
            session_id=session.id,
            qr_token=token,
            expires_at=expires_at,
            qr_svg_data_uri=_render_qr_svg_data_uri(token),
            session_status=session.status.value,
        )

    # ==========================================================
    # 5. STUDENT SELF CHECK-IN (hỗ trợ QR token)
    # ==========================================================

    def process_student_self_check_in(
        self,
        db: Session,
        student_id: UUID,
        session_id: UUID = None,
        qr_token: str = None,
    ) -> dict:
        config = self._get_config(db)
        now_utc = _now_utc()
        now_local = now_utc.astimezone(APP_TZ)

        # Resolve session from QR token or session_id
        if qr_token:
            session = (
                db.query(ClassSession)
                .filter(
                    ClassSession.qr_token == qr_token,
                )
                .first()
            )
            if not session:
                raise APIException(
                    status_code=400,
                    code="INVALID_QR",
                    message="Mã QR không hợp lệ",
                )
            # Check expiry
            if session.qr_expires_at:
                expires_at = session.qr_expires_at
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=APP_TZ)
                if now_utc > expires_at.astimezone(timezone.utc):
                    raise APIException(
                        status_code=400,
                        code="QR_EXPIRED",
                        message="Mã QR đã hết hạn",
                    )
            session_id = session.id
        else:
            session = self._get_session_or_404(db, session_id)

        # Validate: student thuộc lớp
        enrollment = (
            db.query(ClassEnrollment)
            .filter(
                ClassEnrollment.class_id == session.class_id,
                ClassEnrollment.student_id == student_id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
            )
            .first()
        )
        if not enrollment:
            raise APIException(
                status_code=403,
                code="NOT_ENROLLED",
                message="Bạn không thuộc lớp học này",
            )

        # Validate: chưa điểm danh
        self._ensure_payroll_unlocked(db, session)
        existing_record = (
            db.query(AttendanceRecord)
            .filter(
                AttendanceRecord.session_id == session_id,
                AttendanceRecord.student_id == student_id,
            )
            .first()
        )
        if existing_record:
            return {
                "success": False,
                "status": existing_record.status,
                "check_in_time": existing_record.check_in_time,
                "late_minutes": existing_record.late_minutes,
                "message": "Bạn đã điểm danh rồi.",
            }

        # Time logic (Vietnam timezone aware)
        session_start_dt = _session_dt(session.session_date, session.start_time)
        session_end_dt = _session_dt(session.session_date, session.end_time)

        early_minutes = config["early_checkin_min"]
        earliest_allowed = session_start_dt - timedelta(minutes=early_minutes)
        if now_local < earliest_allowed:
            raise APIException(
                status_code=400,
                code="CHECKIN_TOO_EARLY",
                message="Chưa đến giờ điểm danh. Vui lòng quay lại sau.",
            )

        if now_local > session_end_dt:
            raise APIException(
                status_code=400,
                code="SESSION_ENDED",
                message="Buổi học đã kết thúc, không thể điểm danh.",
            )

        # Late logic
        late_minutes = 0
        status = AttendanceStatus.PRESENT

        grace_limit = session_start_dt + timedelta(minutes=config["grace_period_min"])
        if now_local > grace_limit:
            status = AttendanceStatus.LATE
            delta = now_local - session_start_dt
            late_minutes = max(0, int(delta.total_seconds() / 60))

        # Save
        new_record = AttendanceRecord(
            session_id=session_id,
            student_id=student_id,
            marked_by=student_id,
            status=status,
            check_in_time=now_utc,
            late_minutes=late_minutes,
            notes="Tự điểm danh" + (" (QR)" if qr_token else ""),
        )
        db.add(new_record)
        session.attendance_taken = True
        db.flush()

        audit_service.log(
            db=db,
            action=AuditAction.CREATE,
            table_name="attendance_records",
            record_id=new_record.id,
            user_id=student_id,
            new_values={
                "session_id": str(session_id),
                "status": status.value,
                "late_minutes": late_minutes,
                "via_qr": bool(qr_token),
            },
        )
        db.commit()
        if status in (AttendanceStatus.PRESENT, AttendanceStatus.LATE):
            try:
                from app.models.streak import StreakActivityType
                from app.services.streak import streak_service
                streak_service.record_activity(
                    db=db,
                    user_id=student_id,
                    activity_type=StreakActivityType.CLASS_ATTENDANCE,
                    activity_date=session.session_date,
                    ref_id=str(session.id),
                    xp=30,
                )
            except Exception as e:
                print(f"Error recording system streak on self check-in: {e}")
        try:
            self.update_enrollment_attendance_rate(db, session.class_id)
        except Exception as e:
            print(f"Error updating enrollment attendance rate: {e}")
        db.refresh(new_record)

        return {
            "success": True,
            "status": status,
            "check_in_time": new_record.check_in_time,
            "late_minutes": late_minutes,
            "message": "Điểm danh thành công",
        }

    # ==========================================================
    # 6. ATTENDANCE RATE CALCULATION
    # ==========================================================

    def _count_by_status(
        self, db: Session, student_id: UUID, class_id: UUID
    ) -> dict:
        """Đếm số record theo từng status cho 1 student trong 1 class."""
        results = (
            db.query(
                AttendanceRecord.status,
                func.count(AttendanceRecord.id).label("cnt"),
            )
            .join(ClassSession, ClassSession.id == AttendanceRecord.session_id)
            .filter(
                ClassSession.class_id == class_id,
                AttendanceRecord.student_id == student_id,
            )
            .group_by(AttendanceRecord.status)
            .all()
        )

        counts = {
            AttendanceStatus.PRESENT: 0,
            AttendanceStatus.ABSENT: 0,
            AttendanceStatus.LATE: 0,
            AttendanceStatus.EXCUSED: 0,
        }
        for row in results:
            counts[row.status] = row.cnt

        return counts

    def calculate_stats_rate(self, counts: dict) -> float:
        """
        Tỷ lệ cho thống kê hiển thị:
        (PRESENT + LATE) / (PRESENT + LATE + ABSENT) * 100
        EXCUSED loại trừ hoàn toàn khỏi mẫu.
        """
        present = counts[AttendanceStatus.PRESENT]
        late = counts[AttendanceStatus.LATE]
        absent = counts[AttendanceStatus.ABSENT]

        denominator = present + late + absent
        if denominator == 0:
            return 100.0
        return round((present + late) / denominator * 100, 2)

    def calculate_certificate_rate(self, counts: dict) -> float:
        """
        Tỷ lệ cho certificate eligibility:
        (PRESENT + LATE + EXCUSED) / (PRESENT + LATE + ABSENT + EXCUSED) * 100
        EXCUSED tính như attended.
        """
        present = counts[AttendanceStatus.PRESENT]
        late = counts[AttendanceStatus.LATE]
        absent = counts[AttendanceStatus.ABSENT]
        excused = counts[AttendanceStatus.EXCUSED]

        denominator = present + late + absent + excused
        if denominator == 0:
            return 100.0
        return round((present + late + excused) / denominator * 100, 2)

    # ==========================================================
    # 7. STUDENT ATTENDANCE STATS
    # ==========================================================

    def get_student_attendance_stats(
        self, db: Session, class_id: UUID
    ) -> List[StudentAttendanceStats]:
        """Thống kê điểm danh từng học viên trong 1 lớp."""

        # Lấy config threshold
        config = self._get_config(db)
        min_rate = config["min_rate_percent"]

        # Tổng số buổi đã diễn ra (COMPLETED)
        total_sessions = (
            db.query(func.count(ClassSession.id))
            .filter(
                ClassSession.class_id == class_id,
                ClassSession.status == SessionStatus.COMPLETED,
            )
            .scalar()
            or 0
        )

        # Lấy danh sách học viên ACTIVE
        enrollments = (
            db.query(ClassEnrollment, User)
            .join(User, User.id == ClassEnrollment.student_id)
            .filter(
                ClassEnrollment.class_id == class_id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
            )
            .all()
        )

        result = []
        for enrollment, user in enrollments:
            counts = self._count_by_status(db, user.id, class_id)
            stats_rate = self.calculate_stats_rate(counts)
            cert_rate = self.calculate_certificate_rate(counts)

            full_name = f"{user.first_name} {user.last_name}".strip()

            result.append(
                StudentAttendanceStats(
                    student_id=user.id,
                    student_name=full_name,
                    total_sessions=total_sessions,
                    present_count=counts[AttendanceStatus.PRESENT],
                    absent_count=counts[AttendanceStatus.ABSENT],
                    late_count=counts[AttendanceStatus.LATE],
                    excused_count=counts[AttendanceStatus.EXCUSED],
                    attendance_rate=stats_rate,
                    is_certificate_eligible=(cert_rate >= min_rate),
                )
            )

        return result

    # ==========================================================
    # 8. CLASS ATTENDANCE STATS
    # ==========================================================

    def get_class_attendance_stats(
        self, db: Session, class_id: UUID
    ) -> ClassAttendanceStats:
        """Thống kê tổng hợp điểm danh cho 1 lớp."""

        # Lấy thông tin lớp
        class_obj = db.query(Class).filter(Class.id == class_id).first()
        if not class_obj:
            raise APIException(
                status_code=404, code="CLASS_NOT_FOUND", message="Không tìm thấy lớp học"
            )

        config = self._get_config(db)
        min_rate = config["min_rate_percent"]

        total_sessions = (
            db.query(func.count(ClassSession.id))
            .filter(
                ClassSession.class_id == class_id,
                ClassSession.status == SessionStatus.COMPLETED,
            )
            .scalar()
            or 0
        )

        # Lấy danh sách student ACTIVE
        enrollments = (
            db.query(ClassEnrollment.student_id)
            .filter(
                ClassEnrollment.class_id == class_id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
            )
            .all()
        )

        total_students = len(enrollments)
        below_threshold = 0
        total_rate_sum = 0.0

        for (student_id,) in enrollments:
            counts = self._count_by_status(db, student_id, class_id)
            stats_rate = self.calculate_stats_rate(counts)
            total_rate_sum += stats_rate

            cert_rate = self.calculate_certificate_rate(counts)
            if cert_rate < min_rate:
                below_threshold += 1

        avg_rate = round(total_rate_sum / total_students, 2) if total_students > 0 else 100.0

        return ClassAttendanceStats(
            class_id=class_id,
            class_name=class_obj.name,
            total_sessions_held=total_sessions,
            average_attendance_rate=avg_rate,
            students_below_threshold=below_threshold,
            total_students=total_students,
        )

    # ==========================================================
    # 9. ABSENT ALERTS
    # ==========================================================

    def get_absent_alerts(
        self, db: Session, class_id: UUID = None
    ) -> List[AbsentAlertItem]:
        """Danh sách học viên vắng nhiều (absent_count >= threshold)."""

        config = self._get_config(db)
        threshold = config["alert_absence_count"]

        # Sub-query: đếm ABSENT per student per class
        absent_counts = (
            db.query(
                AttendanceRecord.student_id,
                ClassSession.class_id,
                func.count(AttendanceRecord.id).label("absent_count"),
            )
            .join(ClassSession, ClassSession.id == AttendanceRecord.session_id)
            .filter(AttendanceRecord.status == AttendanceStatus.ABSENT)
        )

        if class_id:
            absent_counts = absent_counts.filter(ClassSession.class_id == class_id)

        absent_counts = (
            absent_counts.group_by(AttendanceRecord.student_id, ClassSession.class_id)
            .having(func.count(AttendanceRecord.id) >= threshold)
            .subquery()
        )

        # Join với User và Class để lấy tên
        results = (
            db.query(
                absent_counts.c.student_id,
                absent_counts.c.class_id,
                absent_counts.c.absent_count,
                User.first_name,
                User.last_name,
                Class.name.label("class_name"),
            )
            .join(User, User.id == absent_counts.c.student_id)
            .join(Class, Class.id == absent_counts.c.class_id)
            .order_by(absent_counts.c.absent_count.desc())
            .all()
        )

        alerts = []
        for row in results:
            full_name = f"{row.first_name} {row.last_name}".strip()
            counts = self._count_by_status(db, row.student_id, row.class_id)
            stats_rate = self.calculate_stats_rate(counts)

            alerts.append(
                AbsentAlertItem(
                    student_id=row.student_id,
                    student_name=full_name,
                    class_id=row.class_id,
                    class_name=row.class_name,
                    absent_count=row.absent_count,
                    attendance_rate=stats_rate,
                )
            )

        return alerts

    # ==========================================================
    # 10. CERTIFICATE ELIGIBILITY
    # ==========================================================

    def check_certificate_eligibility(
        self, db: Session, enrollment_id: UUID
    ) -> CertificateEligibilityResponse:
        """Kiểm tra học viên có đủ điều kiện nhận chứng chỉ ảo không."""

        enrollment = (
            db.query(ClassEnrollment)
            .filter(ClassEnrollment.id == enrollment_id)
            .first()
        )
        if not enrollment:
            raise APIException(
                status_code=404,
                code="ENROLLMENT_NOT_FOUND",
                message="Không tìm thấy đăng ký",
            )

        user = db.query(User).filter(User.id == enrollment.student_id).first()
        class_obj = db.query(Class).filter(Class.id == enrollment.class_id).first()

        config = self._get_config(db)
        min_rate = config["min_rate_percent"]

        counts = self._count_by_status(db, enrollment.student_id, enrollment.class_id)
        cert_rate = self.calculate_certificate_rate(counts)

        full_name = f"{user.first_name} {user.last_name}".strip() if user else "N/A"
        class_name = class_obj.name if class_obj else "N/A"

        from app.models.certificate import Certificate
        cert = db.query(Certificate).filter(
            Certificate.class_id == enrollment.class_id,
            Certificate.student_id == enrollment.student_id
        ).first()

        final_grade = float(enrollment.final_grade) if enrollment.final_grade is not None else None
        min_grade = 7.0

        is_eligible = (cert_rate >= min_rate) and (final_grade is not None and final_grade >= min_grade)

        return CertificateEligibilityResponse(
            enrollment_id=enrollment_id,
            student_id=enrollment.student_id,
            student_name=full_name,
            class_name=class_name,
            attendance_rate=cert_rate,
            min_rate_required=min_rate,
            final_grade=final_grade,
            min_grade_required=min_grade,
            is_eligible=is_eligible,
            certificate_code=cert.certificate_code if cert else None,
            certificate_url=cert.certificate_url if cert else None,
            is_issued=cert is not None,
        )

    # ==========================================================
    # 11. UPDATE ENROLLMENT ATTENDANCE RATE
    # ==========================================================

    def update_enrollment_attendance_rate(
        self, db: Session, class_id: UUID
    ) -> int:
        """
        Cập nhật batch cột attendance_rate trên ClassEnrollment
        cho tất cả học viên trong 1 lớp.
        Trả về số enrollment đã cập nhật.
        """
        enrollments = (
            db.query(ClassEnrollment)
            .filter(
                ClassEnrollment.class_id == class_id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
            )
            .all()
        )

        count = 0
        for enrollment in enrollments:
            counts = self._count_by_status(db, enrollment.student_id, class_id)
            rate = self.calculate_stats_rate(counts)
            enrollment.attendance_rate = rate
            count += 1

        db.commit()
        return count

    # ==========================================================
    # 12. ATTENDANCE CONFIG (CRUD via SystemSetting)
    # ==========================================================

    def get_attendance_config(self, db: Session) -> AttendanceConfigResponse:
        config = self._get_config(db)
        return AttendanceConfigResponse(**config)

    def update_attendance_config(
        self, db: Session, data: AttendanceConfigUpdate
    ) -> AttendanceConfigResponse:
        mapping = {
            "min_rate_percent": (CONFIG_MIN_RATE, "Ngưỡng % tối thiểu cho chứng chỉ"),
            "grace_period_min": (CONFIG_GRACE_PERIOD, "Phút ân hạn trước khi tính LATE"),
            "early_checkin_min": (CONFIG_EARLY_CHECKIN, "Check-in sớm tối đa (phút)"),
            "alert_absence_count": (CONFIG_ALERT_ABSENCE, "Số buổi vắng → alert"),
        }

        update_dict = data.model_dump(exclude_unset=True)
        for field, value in update_dict.items():
            if field in mapping:
                key, desc = mapping[field]
                system_setting_service.set_setting(db, key, str(value), desc)

        return self.get_attendance_config(db)

    # ==========================================================
    # 13. P2: AUTO ABSENT ALERTS
    # ==========================================================

    def _emit_absent_threshold_alerts(self, db: Session, session: ClassSession, items) -> None:
        absent_student_ids = [it.student_id for it in items if it.status == AttendanceStatus.ABSENT]
        if not absent_student_ids:
            return
        config = self._get_config(db)
        threshold = int(config.get("alert_absence_count", DEFAULT_ALERT_ABSENCE))
        if threshold <= 0:
            return

        from app.models.notification import NotificationPriority, NotificationType
        from app.models.user import UserStatus
        from app.schemas.system.notification import NotificationCreate
        from app.services.system.notification_service import notification_service

        clazz = db.query(Class).filter(Class.id == session.class_id).first()
        class_name = clazz.name if clazz else "Lớp học"
        admins = db.query(User).filter(
            User.role.in_([UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN]),
            User.status == UserStatus.ACTIVE,
        ).all()

        for sid in set(absent_student_ids):
            counts = self._count_by_status(db, sid, session.class_id)
            absent_total = int(counts.get(AttendanceStatus.ABSENT, 0))
            if absent_total < threshold:
                continue
            student = db.query(User).filter(User.id == sid).first()
            stu_name = f"{student.last_name} {student.first_name}".strip() if student else "Học viên"
            msg = (
                f"Học viên {stu_name} đã vắng {absent_total} buổi tại lớp {class_name} "
                f"(ngưỡng cảnh báo: {threshold} buổi)."
            )
            recipients = {sid}
            if session.teacher_id:
                recipients.add(session.teacher_id)
            if clazz and clazz.teacher_id:
                recipients.add(clazz.teacher_id)
            for adm in admins:
                recipients.add(adm.id)
            admin_ids = {a.id for a in admins}
            for rid in recipients:
                if rid in admin_ids:
                    target_url = "/admin/operations"
                elif rid == sid:
                    target_url = "/student/class"
                else:
                    target_url = f"/teacher/classes/{session.class_id}"
                notification_service.send_notification_sync(
                    db,
                    NotificationCreate(
                        user_id=rid,
                        title="Cảnh báo học viên vắng nhiều",
                        content=msg,
                        notification_type=NotificationType.SYSTEM_ALERT,
                        priority=NotificationPriority.HIGH,
                        action_url=target_url,
                        channels=["in_app"],
                    ),
                )

    # ==========================================================
    # 14. P2: ADMIN OVERRIDE ATTENDANCE (POST-SESSION, AUDITED)
    # ==========================================================

    def admin_override_attendance(
        self,
        db: Session,
        session_id: UUID,
        data: AdminAttendanceOverrideRequest,
        admin_id: UUID,
    ) -> dict:
        session = self._get_session_or_404(db, session_id)
        self._ensure_payroll_unlocked(db, session)

        record = (
            db.query(AttendanceRecord)
            .filter(
                AttendanceRecord.session_id == session_id,
                AttendanceRecord.student_id == data.student_id,
            )
            .first()
        )
        old_status = record.status.value if record and record.status else None
        now_utc = _now_utc()

        if record:
            record.status = data.status
            record.marked_by = admin_id
            override_note = f"[Admin Override] {data.reason}"
            record.notes = f"{data.notes} | {override_note}" if data.notes else override_note
            if data.status in (AttendanceStatus.PRESENT, AttendanceStatus.LATE) and record.check_in_time is None:
                record.check_in_time = now_utc
            target_record = record
        else:
            override_note = f"[Admin Override] {data.reason}"
            target_record = AttendanceRecord(
                session_id=session_id,
                student_id=data.student_id,
                marked_by=admin_id,
                status=data.status,
                check_in_time=now_utc if data.status in (AttendanceStatus.PRESENT, AttendanceStatus.LATE) else None,
                late_minutes=0,
                notes=f"{data.notes} | {override_note}" if data.notes else override_note,
            )
            db.add(target_record)
            db.flush()

        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="attendance_records",
            record_id=target_record.id,
            user_id=admin_id,
            old_values={"status": old_status},
            new_values={
                "status": data.status.value,
                "reason": data.reason,
                "session_id": str(session_id),
                "student_id": str(data.student_id),
            },
        )
        db.commit()
        try:
            self.update_enrollment_attendance_rate(db, session.class_id)
        except Exception:
            pass
        return {
            "session_id": str(session_id),
            "student_id": str(data.student_id),
            "old_status": old_status,
            "new_status": data.status.value,
            "reason": data.reason,
        }

    # ==========================================================
    # 15. P2: STUDENT ABSENCE REQUESTS
    # ==========================================================

    def _serialize_absence_request(self, db: Session, req: AbsenceRequest) -> AbsenceRequestResponse:
        student = db.query(User).filter(User.id == req.student_id).first()
        session = db.query(ClassSession).filter(ClassSession.id == req.session_id).first()
        clazz = db.query(Class).filter(Class.id == req.class_id).first()
        return AbsenceRequestResponse(
            id=req.id,
            student_id=req.student_id,
            student_name=f"{student.last_name} {student.first_name}".strip() if student else None,
            session_id=req.session_id,
            session_date=session.session_date if session else None,
            start_time=session.start_time if session else None,
            end_time=session.end_time if session else None,
            class_id=req.class_id,
            class_name=clazz.name if clazz else None,
            reason=req.reason,
            status=req.status,
            reviewed_by=req.reviewed_by,
            reviewed_at=req.reviewed_at,
            review_note=req.review_note,
            created_at=req.created_at,
        )

    def create_absence_request(
        self, db: Session, student_id: UUID, data: AbsenceRequestCreate
    ) -> AbsenceRequestResponse:
        session = self._get_session_or_404(db, data.session_id)
        if session.status != SessionStatus.SCHEDULED:
            raise APIException(
                status_code=400,
                code="INVALID_SESSION_STATUS",
                message="Chỉ có thể xin nghỉ phép cho buổi học sắp diễn ra (SCHEDULED).",
            )
        today_vn = _now_utc().astimezone(APP_TZ).date()
        if session.session_date < today_vn:
            raise APIException(
                status_code=400,
                code="PAST_SESSION",
                message="Không thể xin nghỉ phép cho buổi học đã qua.",
            )

        enrollment = (
            db.query(ClassEnrollment)
            .filter(
                ClassEnrollment.class_id == session.class_id,
                ClassEnrollment.student_id == student_id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
            )
            .first()
        )
        if not enrollment:
            raise APIException(
                status_code=403,
                code="NOT_ENROLLED",
                message="Bạn không thuộc lớp học của buổi học này.",
            )

        dup = (
            db.query(AbsenceRequest)
            .filter(
                AbsenceRequest.student_id == student_id,
                AbsenceRequest.session_id == session.id,
                AbsenceRequest.status.in_(
                    [AbsenceRequestStatus.PENDING, AbsenceRequestStatus.APPROVED]
                ),
                AbsenceRequest.deleted_at.is_(None),
            )
            .first()
        )
        if dup is not None and getattr(dup, "status", None) in (
            AbsenceRequestStatus.PENDING,
            AbsenceRequestStatus.APPROVED,
        ):
            raise APIException(
                status_code=409,
                code="DUPLICATE_ABSENCE_REQUEST",
                message="Bạn đã gửi đơn xin nghỉ cho buổi học này.",
            )

        req = AbsenceRequest(
            student_id=student_id,
            session_id=session.id,
            class_id=session.class_id,
            reason=data.reason.strip(),
            status=AbsenceRequestStatus.PENDING,
        )
        db.add(req)
        db.flush()

        audit_service.log(
            db=db,
            action=AuditAction.CREATE,
            table_name="absence_requests",
            record_id=req.id,
            user_id=student_id,
            new_values={
                "session_id": str(session.id),
                "class_id": str(session.class_id),
                "reason": req.reason,
                "status": AbsenceRequestStatus.PENDING.value,
            },
        )
        db.commit()
        db.refresh(req)

        try:
            from app.models.notification import NotificationPriority, NotificationType
            from app.schemas.system.notification import NotificationCreate
            from app.services.system.notification_service import notification_service

            teacher_id = session.substitute_teacher_id or session.teacher_id
            if teacher_id:
                student = db.query(User).filter(User.id == student_id).first()
                stu_name = f"{student.last_name} {student.first_name}".strip() if student else "Học viên"
                notification_service.send_notification_sync(
                    db,
                    NotificationCreate(
                        user_id=teacher_id,
                        title="Đơn xin nghỉ phép mới",
                        content=f"{stu_name} xin nghỉ buổi {session.session_date}. Lý do: {req.reason}",
                        notification_type=NotificationType.SYSTEM_ALERT,
                        priority=NotificationPriority.NORMAL,
                        action_url="/teacher/schedule",
                        channels=["in_app"],
                    ),
                )
        except Exception:
            pass

        return self._serialize_absence_request(db, req)

    def list_absence_requests(
        self,
        db: Session,
        current_user: User,
        class_id: Optional[UUID] = None,
        status: Optional[AbsenceRequestStatus] = None,
    ) -> List[AbsenceRequestResponse]:
        q = db.query(AbsenceRequest).filter(AbsenceRequest.deleted_at.is_(None))
        if class_id:
            q = q.filter(AbsenceRequest.class_id == class_id)
        if status:
            q = q.filter(AbsenceRequest.status == status)

        if current_user.role == UserRole.STUDENT:
            q = q.filter(AbsenceRequest.student_id == current_user.id)
        elif current_user.role in (UserRole.TEACHER, UserRole.TA):
            from sqlalchemy import or_

            class_rows = (
                db.query(Class.id)
                .filter(
                    or_(
                        Class.teacher_id == current_user.id,
                        Class.substitute_teacher_id == current_user.id,
                        Class.ta_id == current_user.id,
                    )
                )
                .all()
            )
            cids = [r[0] for r in class_rows]
            if not cids:
                return []
            q = q.filter(AbsenceRequest.class_id.in_(cids))

        rows = q.order_by(AbsenceRequest.created_at.desc()).all()
        return [self._serialize_absence_request(db, r) for r in rows]

    def review_absence_request(
        self,
        db: Session,
        request_id: UUID,
        reviewer: User,
        data: AbsenceRequestReview,
    ) -> AbsenceRequestResponse:
        req = (
            db.query(AbsenceRequest)
            .filter(AbsenceRequest.id == request_id, AbsenceRequest.deleted_at.is_(None))
            .with_for_update()
            .first()
        )
        if not req:
            raise APIException(
                status_code=404,
                code="ABSENCE_REQUEST_NOT_FOUND",
                message="Không tìm thấy đơn xin nghỉ phép.",
            )
        if req.status != AbsenceRequestStatus.PENDING:
            raise APIException(
                status_code=400,
                code="INVALID_STATUS",
                message="Đơn xin nghỉ phép này đã được xử lý.",
            )

        session = self._get_session_or_404(db, req.session_id)
        is_admin = reviewer.role in ADMIN_ROLES
        if not is_admin:
            clazz = db.query(Class).filter(Class.id == req.class_id).first()
            allowed_staff = {
                session.teacher_id,
                session.substitute_teacher_id,
                clazz.teacher_id if clazz else None,
                clazz.ta_id if clazz else None,
            }
            if reviewer.id not in allowed_staff:
                raise APIException(
                    status_code=403,
                    code="FORBIDDEN",
                    message="Bạn không có quyền duyệt đơn xin nghỉ của lớp này.",
                )

        if data.action == "approve":
            self._ensure_payroll_unlocked(db, session)
            req.status = AbsenceRequestStatus.APPROVED
            existing_att = (
                db.query(AttendanceRecord)
                .filter(
                    AttendanceRecord.session_id == req.session_id,
                    AttendanceRecord.student_id == req.student_id,
                )
                .first()
            )
            excused_note = f"Nghỉ có phép: {req.reason}"
            if existing_att:
                existing_att.status = AttendanceStatus.EXCUSED
                existing_att.marked_by = reviewer.id
                existing_att.notes = excused_note
            else:
                db.add(
                    AttendanceRecord(
                        session_id=req.session_id,
                        student_id=req.student_id,
                        marked_by=reviewer.id,
                        status=AttendanceStatus.EXCUSED,
                        late_minutes=0,
                        notes=excused_note,
                    )
                )
            audit_action = AuditAction.APPROVE
        else:
            req.status = AbsenceRequestStatus.REJECTED
            audit_action = AuditAction.REJECT

        req.reviewed_by = reviewer.id
        req.reviewed_at = _now_utc()
        req.review_note = data.review_note

        audit_service.log(
            db=db,
            action=audit_action,
            table_name="absence_requests",
            record_id=req.id,
            user_id=reviewer.id,
            old_values={"status": AbsenceRequestStatus.PENDING.value},
            new_values={
                "status": req.status.value,
                "review_note": data.review_note,
                "session_id": str(req.session_id),
                "student_id": str(req.student_id),
            },
        )
        db.commit()
        db.refresh(req)

        if data.action == "approve":
            try:
                self.update_enrollment_attendance_rate(db, session.class_id)
            except Exception:
                pass

        try:
            from app.models.notification import NotificationPriority, NotificationType
            from app.schemas.system.notification import NotificationCreate
            from app.services.system.notification_service import notification_service

            label = "đã được duyệt (tính nghỉ có phép)" if data.action == "approve" else "đã bị từ chối"
            notification_service.send_notification_sync(
                db,
                NotificationCreate(
                    user_id=req.student_id,
                    title="Kết quả đơn xin nghỉ phép",
                    content=f"Đơn xin nghỉ buổi {session.session_date} của bạn {label}.",
                    notification_type=NotificationType.SYSTEM_ALERT,
                    priority=NotificationPriority.NORMAL,
                    action_url="/student/class",
                    channels=["in_app"],
                ),
            )
        except Exception:
            pass

        return self._serialize_absence_request(db, req)

    # ==========================================================
    # 16. P2: STUDENT PERSONAL ATTENDANCE SUMMARY
    # ==========================================================

    def get_student_class_summary(
        self, db: Session, class_id: UUID, student_id: UUID
    ) -> StudentMyAttendanceSummaryResponse:
        clazz = db.query(Class).filter(Class.id == class_id).first()
        if not clazz:
            raise APIException(status_code=404, code="CLASS_NOT_FOUND", message="Không tìm thấy lớp học.")

        enrollment = (
            db.query(ClassEnrollment)
            .filter(
                ClassEnrollment.class_id == class_id,
                ClassEnrollment.student_id == student_id,
                ClassEnrollment.status.in_([EnrollmentStatus.ACTIVE, EnrollmentStatus.COMPLETED]),
            )
            .first()
        )
        if not enrollment:
            raise APIException(status_code=403, code="NOT_ENROLLED", message="Bạn không thuộc lớp học này.")

        config = self._get_config(db)
        min_rate = float(config["min_rate_percent"])
        alert_absences = int(config["alert_absence_count"])

        total_sessions = (
            db.query(ClassSession)
            .filter(
                ClassSession.class_id == class_id,
                ClassSession.status != SessionStatus.CANCELLED,
                ClassSession.deleted_at.is_(None),
            )
            .count()
        )
        counts = self._count_by_status(db, student_id, class_id)
        present_count = int(counts.get(AttendanceStatus.PRESENT, 0))
        late_count = int(counts.get(AttendanceStatus.LATE, 0))
        absent_count = int(counts.get(AttendanceStatus.ABSENT, 0))
        excused_count = int(counts.get(AttendanceStatus.EXCUSED, 0))
        marked_sessions = present_count + late_count + absent_count + excused_count

        denom = present_count + late_count + absent_count
        attendance_rate = round((present_count + late_count) / denom * 100.0, 1) if denom > 0 else 100.0

        max_allowed = max(0, int(round(total_sessions * (100.0 - min_rate) / 100.0, 6)))
        remaining = max(0, max_allowed - absent_count)

        return StudentMyAttendanceSummaryResponse(
            class_id=class_id,
            class_name=clazz.name,
            total_sessions=int(total_sessions),
            marked_sessions=marked_sessions,
            present_count=present_count,
            late_count=late_count,
            absent_count=absent_count,
            excused_count=excused_count,
            attendance_rate=attendance_rate,
            min_required_rate=min_rate,
            alert_absence_count=alert_absences,
            remaining_allowed_absences=remaining,
            certificate_eligible=attendance_rate >= min_rate,
        )

    # ==========================================================
    # 17. P2: SESSION FEEDBACK & SESSION JOURNAL
    # ==========================================================

    def submit_session_feedback(
        self, db: Session, session_id: UUID, student_id: UUID, data: SessionFeedbackCreate
    ) -> dict:
        session = self._get_session_or_404(db, session_id)
        if session.status != SessionStatus.COMPLETED:
            raise APIException(
                status_code=400,
                code="SESSION_NOT_COMPLETED",
                message="Chỉ có thể đánh giá buổi học đã hoàn thành.",
            )

        enrollment = (
            db.query(ClassEnrollment)
            .filter(
                ClassEnrollment.class_id == session.class_id,
                ClassEnrollment.student_id == student_id,
                ClassEnrollment.status.in_([EnrollmentStatus.ACTIVE, EnrollmentStatus.COMPLETED]),
            )
            .first()
        )
        if not enrollment:
            raise APIException(
                status_code=403,
                code="NOT_ENROLLED",
                message="Bạn không thuộc lớp học của buổi học này.",
            )

        fb = (
            db.query(SessionFeedback)
            .filter(
                SessionFeedback.session_id == session_id,
                SessionFeedback.student_id == student_id,
                SessionFeedback.deleted_at.is_(None),
            )
            .first()
        )
        if fb:
            fb.rating = data.rating
            fb.comment = data.comment.strip() if data.comment else None
        else:
            fb = SessionFeedback(
                session_id=session_id,
                student_id=student_id,
                rating=data.rating,
                comment=data.comment.strip() if data.comment else None,
            )
            db.add(fb)
        db.commit()
        db.refresh(fb)
        return {
            "id": str(fb.id),
            "session_id": str(fb.session_id),
            "rating": int(fb.rating),
            "comment": fb.comment,
        }

    def get_session_feedback_summary(
        self, db: Session, session_id: UUID, current_user: User
    ) -> SessionFeedbackSummaryResponse:
        session = self._get_session_or_404(db, session_id)
        rows = (
            db.query(SessionFeedback)
            .filter(
                SessionFeedback.session_id == session_id,
                SessionFeedback.deleted_at.is_(None),
            )
            .order_by(SessionFeedback.created_at.desc())
            .all()
        )
        dist = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
        for r in rows:
            dist[int(r.rating)] = dist.get(int(r.rating), 0) + 1
        total = len(rows)
        avg = round(sum(int(r.rating) for r in rows) / total, 2) if total > 0 else None

        my_fb = None
        if current_user.role == UserRole.STUDENT:
            for r in rows:
                if r.student_id == current_user.id:
                    my_fb = {
                        "id": str(r.id),
                        "rating": int(r.rating),
                        "comment": r.comment,
                    }
                    break
            return SessionFeedbackSummaryResponse(
                session_id=session_id,
                average_rating=avg,
                total_responses=total,
                distribution=dist,
                my_feedback=my_fb,
                comments=[],
            )

        is_admin = current_user.role in ADMIN_ROLES
        comments: List[SessionFeedbackCommentItem] = []
        for idx, r in enumerate(rows):
            if is_admin:
                stu = db.query(User).filter(User.id == r.student_id).first()
                name = f"{stu.last_name} {stu.first_name}".strip() if stu else f"Học viên #{idx + 1}"
            else:
                name = f"Học viên ẩn danh #{idx + 1}"
            comments.append(
                SessionFeedbackCommentItem(
                    id=r.id,
                    student_name=name,
                    rating=int(r.rating),
                    comment=r.comment,
                    created_at=r.created_at,
                )
            )
        return SessionFeedbackSummaryResponse(
            session_id=session_id,
            average_rating=avg,
            total_responses=total,
            distribution=dist,
            my_feedback=None,
            comments=comments,
        )

    def update_session_journal(
        self,
        db: Session,
        session_id: UUID,
        actor: User,
        data: SessionJournalUpdate,
    ) -> dict:
        session = self._get_session_or_404(db, session_id)
        is_admin = actor.role in ADMIN_ROLES
        if not is_admin:
            clazz = db.query(Class).filter(Class.id == session.class_id).first()
            allowed = {
                session.teacher_id,
                session.substitute_teacher_id,
                clazz.teacher_id if clazz else None,
                clazz.ta_id if clazz else None,
            }
            if actor.id not in allowed:
                raise APIException(
                    status_code=403,
                    code="FORBIDDEN",
                    message="Bạn không có quyền cập nhật nhật ký buổi học này.",
                )

        old_values = {
            "lesson_summary": session.lesson_summary,
            "homework_assigned": session.homework_assigned,
        }
        if data.lesson_summary is not None:
            session.lesson_summary = data.lesson_summary.strip()
        if data.homework_assigned is not None:
            session.homework_assigned = data.homework_assigned.strip()

        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="class_sessions",
            record_id=session.id,
            user_id=actor.id,
            old_values=old_values,
            new_values={
                "event": "session_journal",
                "lesson_summary": session.lesson_summary,
                "homework_assigned": session.homework_assigned,
            },
        )
        db.commit()
        db.refresh(session)
        return {
            "session_id": str(session.id),
            "lesson_summary": session.lesson_summary,
            "homework_assigned": session.homework_assigned,
        }


attendance_service = AttendanceService()