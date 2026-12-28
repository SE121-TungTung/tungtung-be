"""
KPI Auto-Metric Catalog & Real-DB Aggregators (Zero-Manual-Gap KPI Engine).

All 8 supported auto_source keys pull real operational data from PostgreSQL
scoped cleanly to [start_date, end_date] and the staff member's classes.
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.academic import Class, ClassEnrollment, EnrollmentStatus
from app.models.class_post import ClassPost, ClassPostType
from app.models.session_attendance import (
    AttendanceRecord,
    AttendanceStatus,
    ClassSession,
    SessionStatus,
)
from app.models.test import AttemptStatus, Test, TestAttempt
from app.models.user import UserRole
from app.services.system.system_setting_service import system_setting_service

APP_TZ = ZoneInfo("Asia/Ho_Chi_Minh")

AUTO_METRIC_CATALOG: Dict[str, Dict[str, Any]] = {
    "TEACHING_COMPLETION": {
        "key": "TEACHING_COMPLETION",
        "label": "Tỷ lệ dạy đủ buổi theo lịch (gồm dạy thay)",
        "description": "Tính từ các buổi ClassSession được phân công và buổi đi dạy thay đã COMPLETED.",
        "unit": "%",
        "default_min": 0.8,
        "default_max": 1.0,
        "supported_roles": ["teacher", "ta"],
    },
    "ATTENDANCE_RATE": {
        "key": "ATTENDANCE_RATE",
        "label": "Tỷ lệ chuyên cần trung bình các lớp phụ trách",
        "description": "(PRESENT + LATE) / (PRESENT + LATE + ABSENT) trong các lớp phụ trách thuộc kỳ.",
        "unit": "%",
        "default_min": 0.75,
        "default_max": 0.95,
        "supported_roles": ["teacher", "ta"],
    },
    "GRADING_SLA": {
        "key": "GRADING_SLA",
        "label": "Tỷ lệ chấm bài đúng hạn (Grading Queue)",
        "description": "Tỷ lệ bài thi nộp trong kỳ được chấm trong hạn SLA (system_settings: kpi.grading_sla_hours, mặc định 48h).",
        "unit": "%",
        "default_min": 0.7,
        "default_max": 1.0,
        "supported_roles": ["teacher", "ta"],
    },
    "PUNCTUALITY": {
        "key": "PUNCTUALITY",
        "label": "Tỷ lệ lên lớp đúng giờ",
        "description": "Tỷ lệ buổi COMPLETED có actual_start_time <= start_time + grace_period_min (fallback attendance_taken).",
        "unit": "%",
        "default_min": 0.8,
        "default_max": 1.0,
        "supported_roles": ["teacher", "ta"],
    },
    "LESSON_PREP_RATE": {
        "key": "LESSON_PREP_RATE",
        "label": "Tỷ lệ hoàn thành giáo án / học liệu",
        "description": "Tỷ lệ buổi học có đính kèm materials hoặc lớp có bài đăng loại MATERIAL trong kỳ.",
        "unit": "%",
        "default_min": 0.8,
        "default_max": 1.0,
        "supported_roles": ["teacher", "ta"],
    },
    "EXAM_PASS_RATE": {
        "key": "EXAM_PASS_RATE",
        "label": "Tỷ lệ HS đạt điểm trung bình trở lên",
        "description": "Tỷ lệ bài thi GRADED của lớp phụ trách đạt >= kpi.exam_pass_threshold (mặc định 60%).",
        "unit": "%",
        "default_min": 0.4,
        "default_max": 1.0,
        "supported_roles": ["teacher", "ta"],
    },
    "EXAM_HIGH_RATE": {
        "key": "EXAM_HIGH_RATE",
        "label": "Tỷ lệ HS đạt điểm cao",
        "description": "Tỷ lệ bài thi GRADED của lớp phụ trách đạt >= kpi.exam_high_threshold (mặc định 85%).",
        "unit": "%",
        "default_min": 0.0,
        "default_max": 0.25,
        "supported_roles": ["teacher", "ta"],
    },
    "RETENTION_RATE": {
        "key": "RETENTION_RATE",
        "label": "Tỷ lệ duy trì học viên (Retention)",
        "description": "Tỷ lệ học viên ACTIVE/COMPLETED trên tổng ACTIVE + COMPLETED + DROPPED trong lớp phụ trách.",
        "unit": "%",
        "default_min": 0.7,
        "default_max": 1.0,
        "supported_roles": ["teacher", "ta"],
    },
    "STUDENT_SATISFACTION": {
        "key": "STUDENT_SATISFACTION",
        "label": "Điểm hài lòng học viên (Đánh giá buổi học)",
        "description": "Điểm đánh giá trung bình (thang 1-5 sao) từ học viên cho các buổi học trong kỳ.",
        "unit": "score",
        "default_min": 3.5,
        "default_max": 5.0,
        "supported_roles": ["teacher", "ta"],
    },
}

from app.schemas.kpi.kpi import VALID_AUTO_SOURCES as _SCHEMA_AUTO_SOURCES

VALID_AUTO_SOURCES = set(AUTO_METRIC_CATALOG.keys())
assert VALID_AUTO_SOURCES == set(_SCHEMA_AUTO_SOURCES), "AUTO_METRIC_CATALOG and VALID_AUTO_SOURCES diverged"


def list_auto_metric_catalog() -> List[Dict[str, Any]]:
    return list(AUTO_METRIC_CATALOG.values())


def _duration_hours(start_t: time, end_t: time) -> Decimal:
    dt_start = datetime.combine(date(2000, 1, 1), start_t)
    dt_end = datetime.combine(date(2000, 1, 1), end_t)
    seconds = max(0.0, (dt_end - dt_start).total_seconds())
    return (Decimal(str(seconds)) / Decimal("3600")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _ratio(numerator: int, denominator: int) -> Decimal:
    if denominator <= 0:
        return Decimal("0")
    return (Decimal(numerator) / Decimal(denominator)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _get_staff_class_ids(db: Session, staff_id: UUID, role: Optional[UserRole]) -> List[UUID]:
    if role == UserRole.TA:
        rows = db.query(Class.id).filter(Class.ta_id == staff_id, Class.deleted_at.is_(None)).all()
    else:
        rows = (
            db.query(Class.id)
            .filter(
                Class.deleted_at.is_(None),
                (Class.teacher_id == staff_id) | (Class.substitute_teacher_id == staff_id),
            )
            .all()
        )
    return [r[0] for r in rows]


def _get_staff_sessions_in_period(
    db: Session, staff_id: UUID, start_date: date, end_date: date, role: Optional[UserRole]
) -> List[ClassSession]:
    query = db.query(ClassSession).filter(
        ClassSession.session_date >= start_date,
        ClassSession.session_date <= end_date,
        ClassSession.deleted_at.is_(None),
        ClassSession.status != SessionStatus.CANCELLED,
    )
    if role == UserRole.TA:
        class_ids = _get_staff_class_ids(db, staff_id, role)
        if not class_ids:
            return []
        return query.filter(ClassSession.class_id.in_(class_ids)).all()
    return query.filter(
        (ClassSession.teacher_id == staff_id) | (ClassSession.substitute_teacher_id == staff_id)
    ).all()


def compute_teaching_hours(
    db: Session,
    staff_id: UUID,
    start_date: date,
    end_date: date,
    role: Optional[UserRole],
) -> Dict[str, Any]:
    """Compute real teaching hours (in hours, NOT session count) including substitute sessions."""
    sessions = _get_staff_sessions_in_period(db, staff_id, start_date, end_date, role)
    completed = [s for s in sessions if s.status == SessionStatus.COMPLETED]

    regular_hours = Decimal("0.00")
    substitute_hours = Decimal("0.00")
    regular_count = 0
    substitute_count = 0

    for s in completed:
        hrs = _duration_hours(s.start_time, s.end_time)
        if role == UserRole.TA:
            regular_hours += hrs
            regular_count += 1
        elif s.substitute_teacher_id == staff_id:
            substitute_hours += hrs
            substitute_count += 1
        elif s.teacher_id == staff_id and s.substitute_teacher_id is None:
            regular_hours += hrs
            regular_count += 1

    total = (regular_hours + substitute_hours).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {
        "total_hours": total,
        "regular_hours": regular_hours.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        "substitute_hours": substitute_hours.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        "regular_sessions": regular_count,
        "substitute_sessions": substitute_count,
    }


def _no_data(auto_source: str, msg: str = "Chưa có dữ liệu phát sinh trong kỳ") -> Tuple[None, Dict[str, Any]]:
    return None, {"source": auto_source, "numerator": 0, "denominator": 0, "detail": msg}


def _compute_teaching_completion(
    db: Session, staff_id: UUID, start_date: date, end_date: date, role: Optional[UserRole]
) -> Tuple[Optional[Decimal], Dict[str, Any]]:
    sessions = _get_staff_sessions_in_period(db, staff_id, start_date, end_date, role)
    if role == UserRole.TA:
        assigned = sessions
        completed = [s for s in assigned if s.status == SessionStatus.COMPLETED]
        if not assigned:
            return _no_data("TEACHING_COMPLETION")
        val = _ratio(len(completed), len(assigned))
        return val, {
            "source": "TEACHING_COMPLETION",
            "numerator": len(completed),
            "denominator": len(assigned),
            "detail": f"{len(completed)}/{len(assigned)} buổi trợ giảng hoàn thành ({float(val):.1%})",
        }

    # Regular sessions assigned to this teacher (not substituted away)
    assigned_regular = [
        s for s in sessions if s.teacher_id == staff_id and s.substitute_teacher_id is None
    ]
    completed_regular = [s for s in assigned_regular if s.status == SessionStatus.COMPLETED]
    completed_sub = [
        s
        for s in sessions
        if s.substitute_teacher_id == staff_id and s.status == SessionStatus.COMPLETED
    ]
    denom = len(assigned_regular)
    if denom == 0 and not completed_sub:
        return _no_data("TEACHING_COMPLETION")
    if denom == 0:
        val = Decimal("1.0000")
    else:
        val = min(Decimal("1.0000"), _ratio(len(completed_regular) + len(completed_sub), denom))
    sub_note = f" + {len(completed_sub)} buổi dạy thay" if completed_sub else ""
    return val, {
        "source": "TEACHING_COMPLETION",
        "numerator": len(completed_regular) + len(completed_sub),
        "denominator": denom,
        "detail": f"{len(completed_regular)}/{denom} buổi chính{sub_note} ({float(val):.1%})",
    }


def _compute_attendance_rate(
    db: Session, staff_id: UUID, start_date: date, end_date: date, role: Optional[UserRole]
) -> Tuple[Optional[Decimal], Dict[str, Any]]:
    sessions = _get_staff_sessions_in_period(db, staff_id, start_date, end_date, role)
    session_ids = [s.id for s in sessions]
    if not session_ids:
        return _no_data("ATTENDANCE_RATE")

    rows = (
        db.query(AttendanceRecord.status, func.count(AttendanceRecord.id))
        .filter(AttendanceRecord.session_id.in_(session_ids))
        .group_by(AttendanceRecord.status)
        .all()
    )
    counts = {
        AttendanceStatus.PRESENT: 0,
        AttendanceStatus.LATE: 0,
        AttendanceStatus.ABSENT: 0,
    }
    for st, cnt in rows:
        if st in counts:
            counts[st] = cnt

    present_late = counts[AttendanceStatus.PRESENT] + counts[AttendanceStatus.LATE]
    denom = present_late + counts[AttendanceStatus.ABSENT]
    if denom == 0:
        return _no_data("ATTENDANCE_RATE", "Chưa có dữ liệu điểm danh trong kỳ")

    val = _ratio(present_late, denom)
    return val, {
        "source": "ATTENDANCE_RATE",
        "numerator": present_late,
        "denominator": denom,
        "detail": f"Chuyên cần: {present_late}/{denom} lượt có mặt/muộn ({float(val):.1%})",
    }


def _compute_grading_sla(
    db: Session, staff_id: UUID, start_date: date, end_date: date, role: Optional[UserRole]
) -> Tuple[Optional[Decimal], Dict[str, Any]]:
    sla_hours = system_setting_service.get_setting_int(db, "kpi.grading_sla_hours", 48)
    class_ids = _get_staff_class_ids(db, staff_id, role)
    period_start_dt = datetime.combine(start_date, time.min, tzinfo=APP_TZ).astimezone(timezone.utc)
    period_end_dt = datetime.combine(end_date, time.max, tzinfo=APP_TZ).astimezone(timezone.utc)

    test_filter = Test.created_by == staff_id
    if class_ids:
        test_filter = (Test.created_by == staff_id) | (Test.class_id.in_(class_ids))

    attempts = (
        db.query(TestAttempt)
        .join(Test, Test.id == TestAttempt.test_id)
        .filter(
            TestAttempt.deleted_at.is_(None),
            Test.deleted_at.is_(None),
            test_filter,
            TestAttempt.status.in_([AttemptStatus.SUBMITTED, AttemptStatus.GRADED]),
            TestAttempt.submitted_at >= period_start_dt,
            TestAttempt.submitted_at <= period_end_dt,
        )
        .all()
    )

    now_utc = datetime.now(timezone.utc)
    on_time = 0
    overdue_pending = 0
    total_considered = 0

    for att in attempts:
        if att.status == AttemptStatus.GRADED and att.graded_by is None:
            # Skip purely auto-graded attempts
            continue
        sub_at = att.submitted_at
        if not sub_at:
            continue
        if sub_at.tzinfo is None:
            sub_at = sub_at.replace(tzinfo=timezone.utc)
        deadline = sub_at + timedelta(hours=sla_hours)

        if att.status == AttemptStatus.GRADED:
            graded_at = att.graded_at
            if graded_at:
                if graded_at.tzinfo is None:
                    graded_at = graded_at.replace(tzinfo=timezone.utc)
                total_considered += 1
                if graded_at <= deadline:
                    on_time += 1
        elif att.status == AttemptStatus.SUBMITTED:
            if now_utc > deadline:
                total_considered += 1
                overdue_pending += 1

    if total_considered == 0:
        return _no_data("GRADING_SLA", "Chưa có bài chấm thủ công đến hạn trong kỳ")

    val = _ratio(on_time, total_considered)
    overdue_txt = f", {overdue_pending} bài quá hạn" if overdue_pending else ""
    return val, {
        "source": "GRADING_SLA",
        "numerator": on_time,
        "denominator": total_considered,
        "sla_hours": sla_hours,
        "overdue_pending": overdue_pending,
        "detail": f"{on_time}/{total_considered} bài chấm trong {sla_hours}h ({float(val):.1%}){overdue_txt}",
    }


def _compute_punctuality(
    db: Session, staff_id: UUID, start_date: date, end_date: date, role: Optional[UserRole]
) -> Tuple[Optional[Decimal], Dict[str, Any]]:
    grace_min = system_setting_service.get_setting_int(db, "attendance.grace_period_min", 5)
    sessions = _get_staff_sessions_in_period(db, staff_id, start_date, end_date, role)
    completed = [
        s
        for s in sessions
        if s.status == SessionStatus.COMPLETED
        and (
            role == UserRole.TA
            or s.substitute_teacher_id == staff_id
            or (s.teacher_id == staff_id and s.substitute_teacher_id is None)
        )
    ]
    if not completed:
        return _no_data("PUNCTUALITY")

    on_time = 0
    for s in completed:
        if s.actual_start_time is not None:
            actual = s.actual_start_time
            if actual.tzinfo is None:
                actual = actual.replace(tzinfo=timezone.utc)
            scheduled_start = datetime.combine(s.session_date, s.start_time, tzinfo=APP_TZ)
            if actual.astimezone(APP_TZ) <= scheduled_start + timedelta(minutes=grace_min):
                on_time += 1
        elif bool(s.attendance_taken):
            # Fallback for legacy sessions without actual_start_time
            on_time += 1

    val = _ratio(on_time, len(completed))
    return val, {
        "source": "PUNCTUALITY",
        "numerator": on_time,
        "denominator": len(completed),
        "detail": f"{on_time}/{len(completed)} buổi lên lớp đúng giờ ({float(val):.1%})",
    }


def _compute_lesson_prep_rate(
    db: Session, staff_id: UUID, start_date: date, end_date: date, role: Optional[UserRole]
) -> Tuple[Optional[Decimal], Dict[str, Any]]:
    sessions = _get_staff_sessions_in_period(db, staff_id, start_date, end_date, role)
    if not sessions:
        return _no_data("LESSON_PREP_RATE")

    class_ids = list({s.class_id for s in sessions if s.class_id})
    period_start_dt = datetime.combine(start_date, time.min, tzinfo=APP_TZ).astimezone(timezone.utc)
    period_end_dt = datetime.combine(end_date, time.max, tzinfo=APP_TZ).astimezone(timezone.utc)

    classes_with_material_posts: set[UUID] = set()
    if class_ids:
        post_rows = (
            db.query(ClassPost.class_id)
            .filter(
                ClassPost.class_id.in_(class_ids),
                ClassPost.post_type == ClassPostType.MATERIAL,
                ClassPost.deleted_at.is_(None),
                ClassPost.created_at >= period_start_dt,
                ClassPost.created_at <= period_end_dt,
            )
            .distinct()
            .all()
        )
        classes_with_material_posts = {r[0] for r in post_rows}

    prepared = 0
    for s in sessions:
        has_materials = bool(s.materials and len(s.materials) > 0)
        has_class_post = s.class_id in classes_with_material_posts
        if has_materials or has_class_post:
            prepared += 1

    val = _ratio(prepared, len(sessions))
    return val, {
        "source": "LESSON_PREP_RATE",
        "numerator": prepared,
        "denominator": len(sessions),
        "detail": f"{prepared}/{len(sessions)} buổi có giáo án/học liệu ({float(val):.1%})",
    }


def _compute_exam_rate(
    db: Session,
    auto_source: str,
    staff_id: UUID,
    start_date: date,
    end_date: date,
    role: Optional[UserRole],
) -> Tuple[Optional[Decimal], Dict[str, Any]]:
    threshold_key = "kpi.exam_pass_threshold" if auto_source == "EXAM_PASS_RATE" else "kpi.exam_high_threshold"
    default_threshold = 60.0 if auto_source == "EXAM_PASS_RATE" else 85.0
    threshold = system_setting_service.get_setting_float(db, threshold_key, default_threshold)

    class_ids = _get_staff_class_ids(db, staff_id, role)
    if not class_ids:
        return _no_data(auto_source)

    period_start_dt = datetime.combine(start_date, time.min, tzinfo=APP_TZ).astimezone(timezone.utc)
    period_end_dt = datetime.combine(end_date, time.max, tzinfo=APP_TZ).astimezone(timezone.utc)

    attempts = (
        db.query(TestAttempt.percentage_score)
        .join(Test, Test.id == TestAttempt.test_id)
        .filter(
            Test.class_id.in_(class_ids),
            Test.deleted_at.is_(None),
            TestAttempt.deleted_at.is_(None),
            TestAttempt.status == AttemptStatus.GRADED,
            TestAttempt.percentage_score.isnot(None),
            TestAttempt.submitted_at >= period_start_dt,
            TestAttempt.submitted_at <= period_end_dt,
        )
        .all()
    )
    if not attempts:
        return _no_data(auto_source, "Chưa có bài thi đã chấm trong kỳ")

    passed = sum(1 for (score,) in attempts if float(score) >= threshold)
    val = _ratio(passed, len(attempts))
    label = "đạt TB" if auto_source == "EXAM_PASS_RATE" else "đạt điểm cao"
    return val, {
        "source": auto_source,
        "numerator": passed,
        "denominator": len(attempts),
        "threshold": threshold,
        "detail": f"{passed}/{len(attempts)} bài thi {label} (>= {threshold:g}%, {float(val):.1%})",
    }


def _compute_retention_rate(
    db: Session, staff_id: UUID, start_date: date, end_date: date, role: Optional[UserRole]
) -> Tuple[Optional[Decimal], Dict[str, Any]]:
    class_ids = _get_staff_class_ids(db, staff_id, role)
    if not class_ids:
        return _no_data("RETENTION_RATE")

    rows = (
        db.query(ClassEnrollment.status, func.count(ClassEnrollment.id))
        .filter(
            ClassEnrollment.class_id.in_(class_ids),
            ClassEnrollment.deleted_at.is_(None),
            ClassEnrollment.status.in_(
                [EnrollmentStatus.ACTIVE, EnrollmentStatus.COMPLETED, EnrollmentStatus.DROPPED]
            ),
        )
        .group_by(ClassEnrollment.status)
        .all()
    )
    retained = 0
    dropped = 0
    for st, cnt in rows:
        if st in (EnrollmentStatus.ACTIVE, EnrollmentStatus.COMPLETED):
            retained += cnt
        elif st == EnrollmentStatus.DROPPED:
            dropped += cnt

    denom = retained + dropped
    if denom == 0:
        return _no_data("RETENTION_RATE", "Chưa có học viên ghi danh trong kỳ")

    val = _ratio(retained, denom)
    return val, {
        "source": "RETENTION_RATE",
        "numerator": retained,
        "denominator": denom,
        "detail": f"{retained}/{denom} học viên duy trì lớp ({float(val):.1%})",
    }


def _calc_student_satisfaction(
    db: Session, staff_id: UUID, start_date: date, end_date: date, role: Optional[UserRole]
) -> Tuple[Optional[Decimal], Dict[str, Any]]:
    from app.models.session_attendance import SessionFeedback
    from sqlalchemy import and_, or_

    q = (
        db.query(SessionFeedback.rating)
        .join(ClassSession, ClassSession.id == SessionFeedback.session_id)
        .filter(
            ClassSession.session_date >= start_date,
            ClassSession.session_date <= end_date,
            ClassSession.deleted_at.is_(None),
            SessionFeedback.deleted_at.is_(None),
        )
    )
    if role == UserRole.TA:
        class_ids = _get_staff_class_ids(db, staff_id, role)
        if not class_ids:
            return _no_data("STUDENT_SATISFACTION")
        q = q.filter(ClassSession.class_id.in_(class_ids))
    else:
        q = q.filter(
            or_(
                ClassSession.substitute_teacher_id == staff_id,
                and_(
                    ClassSession.substitute_teacher_id.is_(None),
                    ClassSession.teacher_id == staff_id,
                ),
            )
        )

    rows = q.all()
    ratings = [float(r[0]) for r in rows if r and r[0] is not None]
    if not ratings:
        return _no_data("STUDENT_SATISFACTION", "Chưa có đánh giá buổi học từ học viên trong kỳ")

    avg = (Decimal(str(sum(ratings))) / Decimal(str(len(ratings)))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return avg, {
        "source": "STUDENT_SATISFACTION",
        "numerator": round(sum(ratings), 2),
        "denominator": len(ratings),
        "detail": f"Trung bình {float(avg):.2f}/5 sao từ {len(ratings)} lượt đánh giá",
    }


def compute_auto_metric(
    db: Session,
    auto_source: str,
    staff_id: UUID,
    start_date: date,
    end_date: date,
    role: Optional[UserRole],
) -> Tuple[Optional[Decimal], Dict[str, Any]]:
    """Dispatch calculation to the matching real-DB aggregator for auto_source."""
    if auto_source == "TEACHING_COMPLETION":
        return _compute_teaching_completion(db, staff_id, start_date, end_date, role)
    if auto_source == "ATTENDANCE_RATE":
        return _compute_attendance_rate(db, staff_id, start_date, end_date, role)
    if auto_source == "GRADING_SLA":
        return _compute_grading_sla(db, staff_id, start_date, end_date, role)
    if auto_source == "PUNCTUALITY":
        return _compute_punctuality(db, staff_id, start_date, end_date, role)
    if auto_source == "LESSON_PREP_RATE":
        return _compute_lesson_prep_rate(db, staff_id, start_date, end_date, role)
    if auto_source in ("EXAM_PASS_RATE", "EXAM_HIGH_RATE"):
        return _compute_exam_rate(db, auto_source, staff_id, start_date, end_date, role)
    if auto_source == "RETENTION_RATE":
        return _compute_retention_rate(db, staff_id, start_date, end_date, role)
    if auto_source == "STUDENT_SATISFACTION":
        return _calc_student_satisfaction(db, staff_id, start_date, end_date, role)
    return _no_data(auto_source, f"Nguồn tự động không hợp lệ: {auto_source}")
