"""Analytics Router — phân tích học lực lớp, tổng quan trung tâm và xuất báo cáo CSV chuẩn RFC 4180."""

import csv
import io
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import APIException
from app.core.route import ResponseWrapperRoute
from app.dependencies import get_current_active_user, require_any_role
from app.models.academic import Class, ClassEnrollment, ClassStatus, EnrollmentStatus
from app.models.certificate import Certificate
from app.models.flashcard import FlashcardReview
from app.models.lead import Lead, LeadStatus
from app.models.pronunciation import PronunciationPhonemeMastery, PronunciationPractice
from app.models.self_study import StudentMistake
from app.models.streak import UserStreak
from app.models.substitution import SubstitutionRequest
from app.models.test import AttemptStatus, QuestionBank, TestAttempt, TestResponse
from app.models.user import User, UserRole
from app.schemas.base_schema import ApiResponse
from app.services.analytics.analytics_export_service import analytics_export_service

router = APIRouter(
    prefix="/analytics",
    tags=["Analytics"],
    route_class=ResponseWrapperRoute,
)

CORE_SKILLS = ["reading", "listening", "writing", "speaking"]


def _check_class_staff(current_user: User, class_obj: Class) -> None:
    if current_user.role in (UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN, UserRole.OFFICE_ADMIN):
        return
    uid = str(current_user.id)
    is_staff = (
        str(class_obj.teacher_id) == uid
        or (class_obj.substitute_teacher_id and str(class_obj.substitute_teacher_id) == uid)
        or (class_obj.ta_id and str(class_obj.ta_id) == uid)
    )
    if not is_staff:
        raise APIException(
            status_code=403,
            code="AUTH_PERMISSION_DENIED",
            message="Bạn không có quyền xem phân tích học lực của lớp này.",
        )


@router.get("/classes/{class_id}/academic-insights", response_model=ApiResponse[Dict[str, Any]])
def get_class_academic_insights(
    class_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Phân tích học lực lớp học chi tiết: 4 kỹ năng, lỗi sai phổ biến, phát âm IPA và hồ sơ 360° học viên."""
    class_obj = db.query(Class).filter(Class.id == class_id, Class.deleted_at.is_(None)).first()
    if not class_obj:
        raise APIException(status_code=404, code="CLASS_NOT_FOUND", message="Lớp học không tồn tại.")

    _check_class_staff(current_user, class_obj)

    active_enrollments = [
        e for e in class_obj.enrollments
        if e.status == EnrollmentStatus.ACTIVE and e.deleted_at is None and e.student is not None
    ]
    student_ids = [e.student_id for e in active_enrollments]

    if not student_ids:
        return ApiResponse(
            data={
                "class_id": str(class_id),
                "total_students": 0,
                "skill_averages": {sk: None for sk in CORE_SKILLS},
                "mistakes_by_skill": [],
                "top_mistakes": [],
                "pronunciation_summary": {
                    "average_score": None,
                    "weak_phonemes": [],
                },
                "students": [],
            }
        )

    # 1. Skill scores from graded test responses
    skill_totals: Dict[str, List[float]] = {sk: [] for sk in CORE_SKILLS}
    student_skill_totals: Dict[UUID, Dict[str, List[float]]] = {
        sid: {sk: [] for sk in CORE_SKILLS} for sid in student_ids
    }
    student_tests_count: Dict[UUID, int] = {sid: 0 for sid in student_ids}

    attempts_count_rows = (
        db.query(TestAttempt.student_id, func.count(TestAttempt.id))
        .filter(
            TestAttempt.student_id.in_(student_ids),
            TestAttempt.status.in_([AttemptStatus.SUBMITTED, AttemptStatus.GRADED]),
            TestAttempt.deleted_at.is_(None),
        )
        .group_by(TestAttempt.student_id)
        .all()
    )
    for sid, cnt in attempts_count_rows:
        student_tests_count[sid] = int(cnt)

    resp_rows = (
        db.query(
            TestAttempt.student_id,
            QuestionBank.skill_area,
            TestResponse.teacher_band_score,
            TestResponse.ai_band_score,
            TestResponse.band_score,
        )
        .select_from(TestResponse)
        .join(TestAttempt, TestAttempt.id == TestResponse.attempt_id)
        .join(QuestionBank, QuestionBank.id == TestResponse.question_id)
        .filter(
            TestAttempt.student_id.in_(student_ids),
            TestAttempt.status == AttemptStatus.GRADED,
            TestAttempt.deleted_at.is_(None),
        )
        .all()
    )
    for sid, skill_enum, t_score, ai_score, b_score in resp_rows:
        skill = skill_enum.value if hasattr(skill_enum, "value") else str(skill_enum)
        skill = skill.lower()
        if skill not in skill_totals:
            continue
        score = t_score if t_score is not None else (ai_score if ai_score is not None else b_score)
        if score is None:
            continue
        val = float(score)
        skill_totals[skill].append(val)
        if sid in student_skill_totals:
            student_skill_totals[sid][skill].append(val)

    skill_averages: Dict[str, Optional[float]] = {
        sk: round(sum(vals) / len(vals), 2) if vals else None
        for sk, vals in skill_totals.items()
    }

    # 2. StudentMistake breakdown & top mistakes
    mistakes = (
        db.query(StudentMistake)
        .filter(
            StudentMistake.user_id.in_(student_ids),
            StudentMistake.deleted_at.is_(None),
        )
        .all()
    )
    mistakes_skill_map: Dict[str, Dict[str, int]] = {}
    student_mistake_counts: Dict[UUID, Dict[str, int]] = {
        sid: {"total": 0, "unresolved": 0} for sid in student_ids
    }
    question_counter: Dict[tuple[str, str], Dict[str, Any]] = {}

    for m in mistakes:
        sk = (m.skill or "reading").lower()
        if sk not in mistakes_skill_map:
            mistakes_skill_map[sk] = {"total": 0, "unresolved": 0}
        mistakes_skill_map[sk]["total"] += 1
        if not m.is_resolved:
            mistakes_skill_map[sk]["unresolved"] += 1

        if m.user_id in student_mistake_counts:
            student_mistake_counts[m.user_id]["total"] += 1
            if not m.is_resolved:
                student_mistake_counts[m.user_id]["unresolved"] += 1

        q_preview = (m.question_text or "").strip()[:140]
        if q_preview:
            q_key = (sk, q_preview)
            if q_key not in question_counter:
                question_counter[q_key] = {
                    "skill": sk,
                    "question_text": q_preview,
                    "count": 0,
                    "student_ids": set(),
                }
            question_counter[q_key]["count"] += 1
            question_counter[q_key]["student_ids"].add(str(m.user_id))

    mistakes_by_skill = [
        {"skill": sk, "total": counts["total"], "unresolved": counts["unresolved"]}
        for sk, counts in sorted(
            mistakes_skill_map.items(),
            key=lambda item: item[1]["unresolved"],
            reverse=True,
        )
    ]

    top_mistakes = [
        {
            "skill": v["skill"],
            "question_text": v["question_text"],
            "occurrences": v["count"],
            "affected_students": len(v["student_ids"]),
        }
        for v in sorted(question_counter.values(), key=lambda x: x["count"], reverse=True)[:8]
    ]

    # 3. Pronunciation summary & weak phonemes
    pron_rows = (
        db.query(
            PronunciationPractice.student_id,
            func.avg(PronunciationPractice.overall_score),
        )
        .filter(
            PronunciationPractice.student_id.in_(student_ids),
            PronunciationPractice.deleted_at.is_(None),
        )
        .group_by(PronunciationPractice.student_id)
        .all()
    )
    student_pron_avg: Dict[UUID, Optional[float]] = {
        sid: round(float(avg_sc), 1) if avg_sc is not None else None
        for sid, avg_sc in pron_rows
    }
    valid_pron_scores = [v for v in student_pron_avg.values() if v is not None]
    class_pron_avg = (
        round(sum(valid_pron_scores) / len(valid_pron_scores), 1)
        if valid_pron_scores
        else None
    )

    mastery_rows = (
        db.query(
            PronunciationPhonemeMastery.phoneme,
            func.avg(PronunciationPhonemeMastery.avg_score_7d).label("avg_score"),
            func.sum(PronunciationPhonemeMastery.total_attempts).label("attempts"),
            func.count(func.distinct(PronunciationPhonemeMastery.student_id)).label("students_count"),
        )
        .filter(
            PronunciationPhonemeMastery.student_id.in_(student_ids),
            PronunciationPhonemeMastery.deleted_at.is_(None),
        )
        .group_by(PronunciationPhonemeMastery.phoneme)
        .order_by(func.avg(PronunciationPhonemeMastery.avg_score_7d).asc().nullslast())
        .limit(8)
        .all()
    )
    weak_phonemes = [
        {
            "phoneme": r.phoneme,
            "avg_score": round(float(r.avg_score), 1) if r.avg_score is not None else None,
            "total_attempts": int(r.attempts or 0),
            "affected_students": int(r.students_count or 0),
        }
        for r in mastery_rows
    ]

    # 4. 360° Student snapshots
    students_payload: List[Dict[str, Any]] = []
    for enroll in active_enrollments:
        st = enroll.student
        st_skills = {
            sk: round(sum(vals) / len(vals), 2) if vals else None
            for sk, vals in student_skill_totals[st.id].items()
        }
        m_counts = student_mistake_counts[st.id]
        students_payload.append(
            {
                "student_id": str(st.id),
                "student_name": st.full_name,
                "skill_scores": st_skills,
                "unresolved_mistakes": m_counts["unresolved"],
                "total_mistakes": m_counts["total"],
                "avg_pronunciation_score": student_pron_avg.get(st.id),
                "tests_completed": student_tests_count.get(st.id, 0),
            }
        )
    students_payload.sort(key=lambda x: x["student_name"].lower())

    return ApiResponse(
        data={
            "class_id": str(class_id),
            "total_students": len(active_enrollments),
            "skill_averages": skill_averages,
            "mistakes_by_skill": mistakes_by_skill,
            "top_mistakes": top_mistakes,
            "pronunciation_summary": {
                "average_score": class_pron_avg,
                "weak_phonemes": weak_phonemes,
            },
            "students": students_payload,
        }
    )


# ─── Helpers for Center Analytics & RFC 4180 CSV Export ─────────────────────

def _csv_response(rows: List[List[Any]], filename: str) -> Response:
    """Sinh file CSV chuẩn RFC 4180 có UTF-8 BOM để mở tiếng Việt chuẩn trên Excel."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    for row in rows:
        writer.writerow(["" if cell is None else cell for cell in row])
    payload = "\ufeff" + buffer.getvalue()
    return Response(
        content=payload.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


def _xlsx_response(content: bytes, filename: str) -> Response:
    """Trả file Excel (.xlsx) có định dạng đầy đủ, tên file ASCII an toàn cho header."""
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


def _compute_center_overview(db: Session, days: int) -> Dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    since_dt = now_utc - timedelta(days=days)
    wau_since_date = date.today() - timedelta(days=7)

    active_students_rows = (
        db.query(ClassEnrollment.student_id, ClassEnrollment.attendance_rate, ClassEnrollment.final_grade)
        .filter(
            ClassEnrollment.status == EnrollmentStatus.ACTIVE,
            ClassEnrollment.deleted_at.is_(None),
        )
        .all()
    )
    active_student_ids = list({r.student_id for r in active_students_rows})
    att_values = [float(r.attendance_rate) for r in active_students_rows if r.attendance_rate is not None]
    avg_attendance_rate = round(sum(att_values) / len(att_values), 1) if att_values else 0.0

    at_risk_students = {
        r.student_id
        for r in active_students_rows
        if (r.attendance_rate is not None and float(r.attendance_rate) < 80)
        or (r.final_grade is not None and float(r.final_grade) < 7.0)
    }

    active_classes_count = (
        db.query(func.count(Class.id))
        .filter(
            Class.deleted_at.is_(None),
            Class.status.in_([ClassStatus.ACTIVE, ClassStatus.ONGOING, ClassStatus.OPEN, ClassStatus.SCHEDULED]),
        )
        .scalar()
        or 0
    )

    certificates_issued = (
        db.query(func.count(Certificate.id))
        .filter(Certificate.deleted_at.is_(None))
        .scalar()
        or 0
    )

    streak_rows = []
    if active_student_ids:
        streak_rows = (
            db.query(UserStreak)
            .filter(
                UserStreak.user_id.in_(active_student_ids),
                UserStreak.deleted_at.is_(None),
            )
            .all()
        )
    streak_map = {s.user_id: s for s in streak_rows}
    streak_vals = [int(streak_map[sid].current_streak) if sid in streak_map else 0 for sid in active_student_ids]
    avg_streak = round(sum(streak_vals) / len(streak_vals), 1) if streak_vals else 0.0

    wau_count = sum(
        1
        for sid in active_student_ids
        if sid in streak_map and streak_map[sid].last_active_date is not None and streak_map[sid].last_active_date >= wau_since_date
    )
    participation_rate = round((wau_count / len(active_student_ids)) * 100, 1) if active_student_ids else 0.0

    buckets = {
        "0 ngày": 0,
        "1-2 ngày": 0,
        "3-6 ngày": 0,
        "7-13 ngày": 0,
        "14+ ngày": 0,
    }
    for val in streak_vals:
        if val <= 0:
            buckets["0 ngày"] += 1
        elif val <= 2:
            buckets["1-2 ngày"] += 1
        elif val <= 6:
            buckets["3-6 ngày"] += 1
        elif val <= 13:
            buckets["7-13 ngày"] += 1
        else:
            buckets["14+ ngày"] += 1

    # Enrollment funnel
    total_leads = db.query(func.count(Lead.id)).filter(Lead.deleted_at.is_(None)).scalar() or 0
    contacted_leads = (
        db.query(func.count(Lead.id))
        .filter(
            Lead.deleted_at.is_(None),
            Lead.status.in_([LeadStatus.CONTACTED, LeadStatus.CONVERTED]),
        )
        .scalar()
        or 0
    )
    total_enrollments = db.query(func.count(ClassEnrollment.id)).filter(ClassEnrollment.deleted_at.is_(None)).scalar() or 0
    completed_enrollments = (
        db.query(func.count(ClassEnrollment.id))
        .filter(ClassEnrollment.deleted_at.is_(None), ClassEnrollment.status == EnrollmentStatus.COMPLETED)
        .scalar()
        or 0
    )

    tests_submitted = (
        db.query(func.count(TestAttempt.id))
        .filter(
            TestAttempt.deleted_at.is_(None),
            TestAttempt.status.in_([AttemptStatus.SUBMITTED, AttemptStatus.GRADED]),
            TestAttempt.submitted_at >= since_dt,
        )
        .scalar()
        or 0
    )
    flashcard_reviews = (
        db.query(func.count(FlashcardReview.id))
        .filter(FlashcardReview.deleted_at.is_(None), FlashcardReview.updated_at >= since_dt)
        .scalar()
        or 0
    )
    pronunciation_practices = (
        db.query(func.count(PronunciationPractice.id))
        .filter(PronunciationPractice.deleted_at.is_(None), PronunciationPractice.created_at >= since_dt)
        .scalar()
        or 0
    )
    substitutions_count = (
        db.query(func.count(SubstitutionRequest.id))
        .filter(SubstitutionRequest.deleted_at.is_(None), SubstitutionRequest.created_at >= since_dt)
        .scalar()
        or 0
    )

    return {
        "days": days,
        "generated_at": now_utc.isoformat(),
        "kpi": {
            "active_students": len(active_student_ids),
            "active_classes": int(active_classes_count),
            "avg_attendance_rate": avg_attendance_rate,
            "avg_streak": avg_streak,
            "wau_count": wau_count,
            "participation_rate": participation_rate,
            "at_risk_students_count": len(at_risk_students),
            "certificates_issued": int(certificates_issued),
        },
        "enrollment_funnel": [
            {"stage": "Leads tiếp nhận", "count": int(total_leads)},
            {"stage": "Đã liên hệ / Chuyển đổi", "count": int(contacted_leads)},
            {"stage": "Tổng lượt ghi danh", "count": int(total_enrollments)},
            {"stage": "Học viên đang học", "count": len(active_student_ids)},
            {"stage": "Đã hoàn thành", "count": int(completed_enrollments)},
        ],
        "streak_distribution": [{"bucket": k, "count": v} for k, v in buckets.items()],
        "activity_summary": {
            "tests_submitted": int(tests_submitted),
            "flashcard_reviews": int(flashcard_reviews),
            "pronunciation_practices": int(pronunciation_practices),
            "substitutions_count": int(substitutions_count),
        },
    }


def _compute_classes_comparison(db: Session) -> List[Dict[str, Any]]:
    classes = (
        db.query(Class)
        .filter(Class.deleted_at.is_(None))
        .order_by(Class.created_at.desc())
        .all()
    )
    all_streak_rows = db.query(UserStreak).filter(UserStreak.deleted_at.is_(None)).all()
    streak_map = {s.user_id: int(s.current_streak) for s in all_streak_rows}

    items: List[Dict[str, Any]] = []
    for cls in classes:
        active_enrolls = [
            e for e in cls.enrollments
            if e.status == EnrollmentStatus.ACTIVE and e.deleted_at is None
        ]
        att_vals = [float(e.attendance_rate) for e in active_enrolls if e.attendance_rate is not None]
        grade_vals = [float(e.final_grade) for e in active_enrolls if e.final_grade is not None]
        streak_vals = [streak_map.get(e.student_id, 0) for e in active_enrolls]
        at_risk = sum(
            1
            for e in active_enrolls
            if (e.attendance_rate is not None and float(e.attendance_rate) < 80)
            or (e.final_grade is not None and float(e.final_grade) < 7.0)
        )
        max_st = int(cls.max_students or 0)
        cur_st = len(active_enrolls) if active_enrolls else int(cls.current_students or 0)
        fill_rate = round((cur_st / max_st) * 100, 1) if max_st > 0 else 0.0

        items.append(
            {
                "class_id": str(cls.id),
                "class_name": cls.name,
                "course_name": cls.course.name if getattr(cls, "course", None) else "—",
                "teacher_name": cls.teacher.full_name if getattr(cls, "teacher", None) else "—",
                "status": cls.status.value if hasattr(cls.status, "value") else str(cls.status),
                "current_students": cur_st,
                "max_students": max_st,
                "fill_rate": fill_rate,
                "avg_attendance_rate": round(sum(att_vals) / len(att_vals), 1) if att_vals else 0.0,
                "avg_streak": round(sum(streak_vals) / len(streak_vals), 1) if streak_vals else 0.0,
                "avg_grade": round(sum(grade_vals) / len(grade_vals), 2) if grade_vals else None,
                "at_risk_count": at_risk,
            }
        )
    return items


@router.get("/center/overview", response_model=ApiResponse[Dict[str, Any]])
def get_center_analytics_overview(
    days: int = Query(30, ge=7, le=365),
    db: Session = Depends(get_db),
    _: User = Depends(require_any_role(UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN)),
):
    """Tổng quan sức khỏe học tập & vận hành toàn trung tâm (có cache 30s)."""
    from app.core.cache import cache_get_json, cache_set_json

    cache_key = f"cache:analytics:center_overview:{days}"
    cached = cache_get_json(cache_key)
    if cached is not None:
        return ApiResponse(data=cached)

    result = _compute_center_overview(db, days)
    cache_set_json(cache_key, result, ttl_seconds=30)
    return ApiResponse(data=result)


@router.get("/center/classes-comparison", response_model=ApiResponse[List[Dict[str, Any]]])
def get_center_classes_comparison(
    db: Session = Depends(get_db),
    _: User = Depends(require_any_role(UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN)),
):
    """Bảng so sánh sức khỏe tất cả các lớp học trong trung tâm."""
    return ApiResponse(data=_compute_classes_comparison(db))


@router.get("/center/export-csv")
def export_center_analytics_csv(
    days: int = Query(30, ge=7, le=365),
    db: Session = Depends(get_db),
    _: User = Depends(require_any_role(UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN)),
):
    """Xuất báo cáo tổng quan trung tâm định dạng CSV (UTF-8 BOM, RFC 4180)."""
    overview = _compute_center_overview(db, days)
    classes = _compute_classes_comparison(db)
    kpi = overview["kpi"]
    act = overview["activity_summary"]
    today_str = date.today().isoformat()

    rows: List[List[Any]] = [
        ["BÁO CÁO PHÂN TÍCH TRUNG TÂM TUNGTUNG"],
        ["Ngày xuất", today_str, "Khoảng thời gian (ngày)", days],
        [],
        ["1. CHỈ SỐ TỔNG QUAN"],
        ["Chỉ số", "Giá trị"],
        ["Học viên đang học", kpi["active_students"]],
        ["Lớp đang hoạt động", kpi["active_classes"]],
        ["Tỷ lệ chuyên cần TB (%)", kpi["avg_attendance_rate"]],
        ["Chuỗi học tập TB (ngày)", kpi["avg_streak"]],
        ["Học viên hoạt động 7 ngày (WAU)", kpi["wau_count"]],
        ["Tỷ lệ tham gia tuần (%)", kpi["participation_rate"]],
        ["Học viên cần lưu ý (At-Risk)", kpi["at_risk_students_count"]],
        ["Chứng chỉ đã cấp", kpi["certificates_issued"]],
        ["Bài thi đã nộp (trong kỳ)", act["tests_submitted"]],
        ["Lượt ôn Flashcard (trong kỳ)", act["flashcard_reviews"]],
        ["Lượt luyện phát âm (trong kỳ)", act["pronunciation_practices"]],
        ["Yêu cầu dạy thay (trong kỳ)", act["substitutions_count"]],
        [],
        ["2. SO SÁNH SỨC KHỎE LỚP HỌC"],
        [
            "Tên lớp",
            "Khóa học",
            "Giảng viên",
            "Trạng thái",
            "Sĩ số",
            "Sĩ số tối đa",
            "Tỷ lệ lấp đầy (%)",
            "Chuyên cần TB (%)",
            "Chuỗi TB (ngày)",
            "Điểm TB",
            "Số HV At-Risk",
        ],
    ]
    for c in classes:
        rows.append([
            c["class_name"],
            c["course_name"],
            c["teacher_name"],
            c["status"],
            c["current_students"],
            c["max_students"],
            c["fill_rate"],
            c["avg_attendance_rate"],
            c["avg_streak"],
            c["avg_grade"] if c["avg_grade"] is not None else "",
            c["at_risk_count"],
        ])

    return _csv_response(rows, f"tungtung-center-analytics-{today_str}.csv")


@router.get("/classes/{class_id}/export-csv")
def export_class_analytics_csv(
    class_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Xuất báo cáo chi tiết học viên của một lớp định dạng CSV (UTF-8 BOM, RFC 4180)."""
    class_obj = db.query(Class).filter(Class.id == class_id, Class.deleted_at.is_(None)).first()
    if not class_obj:
        raise APIException(status_code=404, code="CLASS_NOT_FOUND", message="Lớp học không tồn tại.")

    _check_class_staff(current_user, class_obj)

    insights_resp = get_class_academic_insights(class_id=class_id, db=db, current_user=current_user)
    insights_data = insights_resp.data or {}
    snapshot_map = {st["student_id"]: st for st in insights_data.get("students", [])}

    active_enrolls = [
        e for e in class_obj.enrollments
        if e.status == EnrollmentStatus.ACTIVE and e.deleted_at is None and e.student is not None
    ]
    student_ids = [e.student_id for e in active_enrolls]
    streak_map: Dict[UUID, UserStreak] = {}
    if student_ids:
        for s_row in db.query(UserStreak).filter(UserStreak.user_id.in_(student_ids), UserStreak.deleted_at.is_(None)).all():
            streak_map[s_row.user_id] = s_row

    today_str = date.today().isoformat()
    rows: List[List[Any]] = [
        ["BÁO CÁO CHI TIẾT LỚP HỌC", class_obj.name],
        ["Ngày xuất", today_str, "Tổng học viên", len(active_enrolls)],
        [],
        [
            "Họ tên",
            "Email",
            "Chuyên cần (%)",
            "Điểm cuối kỳ",
            "Chuỗi hiện tại",
            "Chuỗi dài nhất",
            "Reading",
            "Listening",
            "Writing",
            "Speaking",
            "Bài thi đã nộp",
            "Lỗi chưa khắc phục",
            "Phát âm TB",
            "Cảnh báo At-Risk",
        ],
    ]

    for enroll in sorted(active_enrolls, key=lambda e: e.student.full_name.lower()):
        st = enroll.student
        snap = snapshot_map.get(str(st.id), {})
        sk = snap.get("skill_scores", {})
        sr = streak_map.get(st.id)
        att_rate = float(enroll.attendance_rate) if enroll.attendance_rate is not None else 0.0
        final_g = float(enroll.final_grade) if enroll.final_grade is not None else None
        is_at_risk = att_rate < 80 or (final_g is not None and final_g < 7.0)

        rows.append([
            st.full_name,
            st.email,
            round(att_rate, 1),
            final_g if final_g is not None else "",
            int(sr.current_streak) if sr else 0,
            int(sr.longest_streak) if sr else 0,
            sk.get("reading") if sk.get("reading") is not None else "",
            sk.get("listening") if sk.get("listening") is not None else "",
            sk.get("writing") if sk.get("writing") is not None else "",
            sk.get("speaking") if sk.get("speaking") is not None else "",
            snap.get("tests_completed", 0),
            snap.get("unresolved_mistakes", 0),
            snap.get("avg_pronunciation_score") if snap.get("avg_pronunciation_score") is not None else "",
            "Có" if is_at_risk else "Không",
        ])

    return _csv_response(rows, f"tungtung-class-report-{today_str}.csv")


@router.get("/center/export-xlsx")
def export_center_analytics_xlsx(
    days: int = Query(30, ge=7, le=365),
    db: Session = Depends(get_db),
    _: User = Depends(require_any_role(UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN)),
):
    """Xuất báo cáo tổng quan trung tâm định dạng Excel (.xlsx) có định dạng đầy đủ."""
    overview = _compute_center_overview(db, days)
    classes = _compute_classes_comparison(db)
    xlsx_bytes, filename = analytics_export_service.build_center_analytics_xlsx(
        overview=overview,
        classes=classes,
        days=days,
    )
    return _xlsx_response(xlsx_bytes, filename)


@router.get("/classes/{class_id}/export-xlsx")
def export_class_analytics_xlsx(
    class_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Xuất báo cáo chi tiết học viên của một lớp định dạng Excel (.xlsx) có định dạng đầy đủ."""
    class_obj = db.query(Class).filter(Class.id == class_id, Class.deleted_at.is_(None)).first()
    if not class_obj:
        raise APIException(status_code=404, code="CLASS_NOT_FOUND", message="Lớp học không tồn tại.")

    _check_class_staff(current_user, class_obj)

    insights_resp = get_class_academic_insights(class_id=class_id, db=db, current_user=current_user)
    insights_data = insights_resp.data or {}

    active_enrolls = [
        e for e in class_obj.enrollments
        if e.status == EnrollmentStatus.ACTIVE and e.deleted_at is None and e.student is not None
    ]
    student_ids = [e.student_id for e in active_enrolls]
    streak_map: Dict[UUID, UserStreak] = {}
    if student_ids:
        for s_row in db.query(UserStreak).filter(UserStreak.user_id.in_(student_ids), UserStreak.deleted_at.is_(None)).all():
            streak_map[s_row.user_id] = s_row

    xlsx_bytes, filename = analytics_export_service.build_class_analytics_xlsx(
        class_obj=class_obj,
        insights_data=insights_data,
        active_enrolls=active_enrolls,
        streak_map=streak_map,
    )
    return _xlsx_response(xlsx_bytes, filename)


@router.get("/operations/overview", response_model=ApiResponse[Dict[str, Any]])
def get_operations_overview(
    month: Optional[str] = Query(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    period_id: Optional[UUID] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_any_role(UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN)
    ),
):
    """Tổng quan vận hành ERP 3 phía theo tháng (buổi học, chuyên cần, tải giảng dạy, KPI, lương/doanh thu, hàng chờ)."""
    from app.services.analytics.operations_service import operations_overview_service

    data = operations_overview_service.get_operations_overview(
        db=db, month=month, period_id=period_id
    )
    return ApiResponse(success=True, data=data, message="Lấy tổng quan vận hành thành công")
