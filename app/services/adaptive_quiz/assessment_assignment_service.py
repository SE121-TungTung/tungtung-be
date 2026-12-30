"""Service layer for teacher-assigned adaptive assessment (CAT) progress checks."""

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.exceptions import APIException
from app.models.academic import Class, ClassEnrollment, EnrollmentStatus
from app.models.adaptive_quiz import (
    AdaptiveAssessmentAssignment,
    AdaptiveAssignmentStatus,
    AdaptiveQuizSession,
    AdaptiveSessionPurpose,
    AdaptiveSessionStatus,
)
from app.models.session_attendance import ClassSession
from app.models.user import User, UserRole
from app.repositories.adaptive_quiz_repository import (
    AdaptiveAssessmentAssignmentRepository,
    AdaptiveQuizSessionRepository,
)
from app.services.adaptive_quiz.adaptive_quiz_service import AdaptiveQuizService
from app.services.adaptive_quiz.cat_engine import VALID_SESSION_SKILLS, theta_to_band

logger = logging.getLogger(__name__)

ADMIN_ROLES = {
    UserRole.OFFICE_ADMIN,
    UserRole.CENTER_ADMIN,
    UserRole.SYSTEM_ADMIN,
}

BAND_BUCKETS: List[str] = ["3.5", "4.5", "5.5", "6.5", "7.5", "8.5", "9.0"]


def _role_enum(role: Any) -> Optional[UserRole]:
    if isinstance(role, UserRole):
        return role
    try:
        return UserRole(str(role))
    except ValueError:
        return None


def _full_name(user: Optional[User]) -> str:
    if not user:
        return "Học viên"
    name = getattr(user, "full_name", None)
    if name:
        return str(name)
    first = getattr(user, "first_name", "") or ""
    last = getattr(user, "last_name", "") or ""
    combined = f"{last} {first}".strip()
    return combined or str(getattr(user, "id", "Học viên"))


class AssessmentAssignmentService:
    def __init__(self, quiz_service: Optional[AdaptiveQuizService] = None):
        self.assignment_repo = AdaptiveAssessmentAssignmentRepository()
        self.session_repo = AdaptiveQuizSessionRepository()
        self.quiz_service = quiz_service or AdaptiveQuizService()

    def _get_class_or_404(self, db: Session, class_id: UUID) -> Class:
        class_obj = (
            db.query(Class)
            .filter(Class.id == class_id, Class.deleted_at.is_(None))
            .first()
        )
        if not class_obj:
            raise APIException(
                status_code=404,
                code="CLASS_NOT_FOUND",
                message="Không tìm thấy lớp học",
            )
        return class_obj

    def _assert_staff_can_manage_class(
        self, db: Session, current_user: User, class_obj: Class
    ) -> None:
        role = _role_enum(current_user.role)
        if role in ADMIN_ROLES:
            return

        if role in (UserRole.TEACHER, UserRole.TA):
            owns = (
                class_obj.teacher_id == current_user.id
                or class_obj.ta_id == current_user.id
                or class_obj.substitute_teacher_id == current_user.id
            )
            if owns:
                return

            has_sub_session = (
                db.query(ClassSession.id)
                .filter(
                    ClassSession.class_id == class_obj.id,
                    ClassSession.substitute_teacher_id == current_user.id,
                    ClassSession.deleted_at.is_(None),
                )
                .first()
            )
            if has_sub_session:
                return

        raise APIException(
            status_code=403,
            code="PERMISSION_DENIED",
            message="Bạn không có quyền quản lý bài đánh giá của lớp học này",
        )

    def _get_active_enrollments(self, db: Session, class_id: UUID) -> List[ClassEnrollment]:
        return (
            db.query(ClassEnrollment)
            .filter(
                ClassEnrollment.class_id == class_id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
                ClassEnrollment.deleted_at.is_(None),
            )
            .all()
        )

    async def create_assignment(
        self,
        db: Session,
        current_user: User,
        class_id: UUID,
        title: str,
        skill_area: str = "mixed",
        max_items: int = 20,
        due_at: Optional[datetime] = None,
        note: Optional[str] = None,
    ) -> AdaptiveAssessmentAssignment:
        class_obj = self._get_class_or_404(db, class_id)
        self._assert_staff_can_manage_class(db, current_user, class_obj)

        normalized_skill = skill_area.strip().lower()
        if normalized_skill not in VALID_SESSION_SKILLS:
            raise APIException(
                status_code=400,
                code="INVALID_SKILL_AREA",
                message="Kỹ năng hỗ trợ: reading, listening, grammar, vocabulary hoặc mixed",
            )

        assignment = AdaptiveAssessmentAssignment(
            id=uuid.uuid4(),
            class_id=class_id,
            title=title.strip(),
            skill_area=normalized_skill,
            max_items=max_items,
            due_at=due_at,
            status=AdaptiveAssignmentStatus.ACTIVE.value,
            note=note,
            created_by=current_user.id,
            updated_by=current_user.id,
        )
        db.add(assignment)
        db.commit()
        db.refresh(assignment)

        # Notify active enrolled students (non-blocking failure)
        try:
            enrollments = self._get_active_enrollments(db, class_id)
            student_ids = [e.student_id for e in enrollments if e.student_id]
            if student_ids:
                from app.services.system.notification_service import notification_service
                await notification_service.broadcast_notification(
                    db=db,
                    user_ids=student_ids,
                    title=f"Bài đánh giá năng lực mới: {assignment.title}",
                    content=(
                        f"Giáo viên vừa giao bài đánh giá thích ứng ({normalized_skill}) "
                        f"cho lớp {class_obj.name}."
                    ),
                    priority="normal",
                    action_url="/student/assessments",
                    notification_type="assignment",
                )
        except Exception as exc:
            logger.warning("Failed to broadcast CAT assignment notification: %s", exc)

        return assignment

    def list_for_class(
        self, db: Session, current_user: User, class_id: UUID
    ) -> List[Dict[str, Any]]:
        class_obj = self._get_class_or_404(db, class_id)
        self._assert_staff_can_manage_class(db, current_user, class_obj)

        assignments = self.assignment_repo.list_by_class(db, class_id)
        enrollments = self._get_active_enrollments(db, class_id)
        total_students = len(enrollments)

        result: List[Dict[str, Any]] = []
        for a in assignments:
            sessions = self.session_repo.list_sessions_for_assignment(db, a.id)
            completed_users = {
                s.user_id for s in sessions if s.status == AdaptiveSessionStatus.COMPLETED.value
            }
            result.append(
                {
                    "id": a.id,
                    "class_id": a.class_id,
                    "class_name": class_obj.name,
                    "title": a.title,
                    "skill_area": a.skill_area,
                    "max_items": a.max_items,
                    "due_at": a.due_at,
                    "status": a.status,
                    "note": a.note,
                    "created_at": a.created_at,
                    "total_students": total_students,
                    "completed_count": len(completed_users),
                }
            )
        return result

    def list_my_assignments(self, db: Session, current_user: User) -> List[Dict[str, Any]]:
        enrollments = (
            db.query(ClassEnrollment)
            .filter(
                ClassEnrollment.student_id == current_user.id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
                ClassEnrollment.deleted_at.is_(None),
            )
            .all()
        )
        class_ids = [e.class_id for e in enrollments]
        if not class_ids:
            return []

        classes = db.query(Class).filter(Class.id.in_(class_ids)).all()
        class_name_map = {c.id: c.name for c in classes}

        assignments = self.assignment_repo.list_by_class_ids(db, class_ids)
        items: List[Dict[str, Any]] = []
        for a in assignments:
            latest = self.session_repo.get_latest_session_by_assignment(
                db, current_user.id, a.id
            )
            session_status = latest.status if latest else "not_started"
            est_band = (
                float(latest.estimated_band)
                if latest and latest.estimated_band is not None
                else None
            )
            items.append(
                {
                    "id": a.id,
                    "class_id": a.class_id,
                    "class_name": class_name_map.get(a.class_id, ""),
                    "title": a.title,
                    "skill_area": a.skill_area,
                    "max_items": a.max_items,
                    "due_at": a.due_at,
                    "status": a.status,
                    "note": a.note,
                    "created_at": a.created_at,
                    "my_session_id": latest.id if latest else None,
                    "my_session_status": session_status,
                    "my_estimated_band": est_band,
                }
            )
        return items

    def start_assignment(
        self, db: Session, current_user: User, assignment_id: UUID
    ) -> AdaptiveQuizSession:
        assignment = self.assignment_repo.get_by_id(db, assignment_id)
        if not assignment:
            raise APIException(
                status_code=404,
                code="ASSIGNMENT_NOT_FOUND",
                message="Không tìm thấy bài đánh giá được giao",
            )

        enrolled = (
            db.query(ClassEnrollment.id)
            .filter(
                ClassEnrollment.class_id == assignment.class_id,
                ClassEnrollment.student_id == current_user.id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
                ClassEnrollment.deleted_at.is_(None),
            )
            .first()
        )
        if not enrolled:
            raise APIException(
                status_code=403,
                code="NOT_ENROLLED",
                message="Bạn không thuộc lớp học được giao bài đánh giá này",
            )

        if assignment.status != AdaptiveAssignmentStatus.ACTIVE.value:
            raise APIException(
                status_code=400,
                code="ASSIGNMENT_CLOSED",
                message="Bài đánh giá này đã đóng",
            )

        if assignment.due_at is not None:
            now = datetime.now(timezone.utc)
            due = assignment.due_at
            if due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
            if now > due:
                raise APIException(
                    status_code=400,
                    code="ASSIGNMENT_OVERDUE",
                    message="Bài đánh giá này đã quá hạn nộp",
                )

        # Resume completed check: if student already completed this assignment, return it
        latest = self.session_repo.get_latest_session_by_assignment(
            db, current_user.id, assignment.id
        )
        if latest and latest.status == AdaptiveSessionStatus.COMPLETED.value:
            raise APIException(
                status_code=400,
                code="ASSIGNMENT_ALREADY_COMPLETED",
                message="Bạn đã hoàn thành bài đánh giá này",
            )

        return self.quiz_service.start_session(
            db=db,
            current_user=current_user,
            skill_area=assignment.skill_area,
            max_items=assignment.max_items,
            purpose=AdaptiveSessionPurpose.PROGRESS_CHECK.value,
            assignment_id=assignment.id,
            bypass_daily_limit=True,
        )

    def close_assignment(
        self, db: Session, current_user: User, assignment_id: UUID
    ) -> AdaptiveAssessmentAssignment:
        assignment = self.assignment_repo.get_by_id(db, assignment_id)
        if not assignment:
            raise APIException(
                status_code=404,
                code="ASSIGNMENT_NOT_FOUND",
                message="Không tìm thấy bài đánh giá được giao",
            )
        class_obj = self._get_class_or_404(db, assignment.class_id)
        self._assert_staff_can_manage_class(db, current_user, class_obj)

        assignment.status = AdaptiveAssignmentStatus.CLOSED.value
        assignment.updated_by = current_user.id
        db.commit()
        db.refresh(assignment)
        return assignment

    def get_report(
        self, db: Session, current_user: User, assignment_id: UUID
    ) -> Dict[str, Any]:
        assignment = self.assignment_repo.get_by_id(db, assignment_id)
        if not assignment:
            raise APIException(
                status_code=404,
                code="ASSIGNMENT_NOT_FOUND",
                message="Không tìm thấy bài đánh giá được giao",
            )
        class_obj = self._get_class_or_404(db, assignment.class_id)
        self._assert_staff_can_manage_class(db, current_user, class_obj)

        enrollments = self._get_active_enrollments(db, assignment.class_id)
        student_ids = [e.student_id for e in enrollments]
        users = (
            db.query(User).filter(User.id.in_(student_ids)).all()
            if student_ids
            else []
        )
        user_map = {u.id: u for u in users}

        sessions = self.session_repo.list_sessions_for_assignment(db, assignment.id)
        session_by_student: Dict[UUID, AdaptiveQuizSession] = {}
        for s in sessions:
            existing = session_by_student.get(s.user_id)
            if existing is None or (
                existing.status != AdaptiveSessionStatus.COMPLETED.value
                and s.status == AdaptiveSessionStatus.COMPLETED.value
            ):
                session_by_student[s.user_id] = s

        histogram: Dict[str, int] = {b: 0 for b in BAND_BUCKETS}
        rows: List[Dict[str, Any]] = []
        completed_count = 0

        for sid in student_ids:
            u = user_map.get(sid)
            s = session_by_student.get(sid)
            if not s:
                rows.append(
                    {
                        "student_id": sid,
                        "name": _full_name(u),
                        "status": "not_started",
                        "session_id": None,
                        "band": None,
                        "theta": None,
                        "se": None,
                        "prior_band": None,
                        "delta_theta": None,
                        "skill_breakdown": None,
                    }
                )
                continue

            if s.status == AdaptiveSessionStatus.COMPLETED.value:
                completed_count += 1
                final_theta = float(s.theta_final) if s.theta_final is not None else float(s.theta_current)
                final_se = float(s.se_final) if s.se_final is not None else float(s.se_current)
                band = (
                    float(s.estimated_band)
                    if s.estimated_band is not None
                    else theta_to_band(final_theta)
                )
                bucket_key = f"{band:.1f}"
                if bucket_key in histogram:
                    histogram[bucket_key] += 1

                report_data = s.report if isinstance(s.report, dict) else {}
                prior_band = report_data.get("prior_band")
                delta_theta = report_data.get("delta_theta")
                if prior_band is None and assignment.created_at is not None:
                    prior_sess = self.session_repo.get_latest_completed_before(
                        db, sid, assignment.skill_area, assignment.created_at
                    )
                    if prior_sess and prior_sess.theta_final is not None:
                        prior_theta = float(prior_sess.theta_final)
                        prior_band = (
                            float(prior_sess.estimated_band)
                            if prior_sess.estimated_band is not None
                            else theta_to_band(prior_theta)
                        )
                        delta_theta = round(final_theta - prior_theta, 4)

                rows.append(
                    {
                        "student_id": sid,
                        "name": _full_name(u),
                        "status": "completed",
                        "session_id": s.id,
                        "band": band,
                        "theta": round(final_theta, 4),
                        "se": round(final_se, 4),
                        "prior_band": prior_band,
                        "delta_theta": delta_theta,
                        "skill_breakdown": s.skill_breakdown,
                    }
                )
            else:
                rows.append(
                    {
                        "student_id": sid,
                        "name": _full_name(u),
                        "status": s.status,
                        "session_id": s.id,
                        "band": None,
                        "theta": round(float(s.theta_current), 4),
                        "se": round(float(s.se_current), 4),
                        "prior_band": None,
                        "delta_theta": None,
                        "skill_breakdown": None,
                    }
                )

        total_students = len(student_ids)
        completion_rate = (
            round(completed_count / total_students, 4) if total_students > 0 else 0.0
        )

        return {
            "assignment_id": assignment.id,
            "class_id": assignment.class_id,
            "title": assignment.title,
            "skill_area": assignment.skill_area,
            "status": assignment.status,
            "due_at": assignment.due_at,
            "total_students": total_students,
            "completed_count": completed_count,
            "completion_rate": completion_rate,
            "band_distribution": [
                {"band": b, "count": histogram[b]} for b in BAND_BUCKETS
            ],
            "students": rows,
        }
