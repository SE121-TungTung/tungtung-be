"""Analytics Router — phân tích học lực chi tiết theo kỹ năng, lỗi sai và phát âm."""

from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import APIException
from app.core.route import ResponseWrapperRoute
from app.dependencies import get_current_active_user
from app.models.academic import Class, EnrollmentStatus
from app.models.pronunciation import PronunciationPhonemeMastery, PronunciationPractice
from app.models.self_study import StudentMistake
from app.models.test import AttemptStatus, QuestionBank, TestAttempt, TestResponse
from app.models.user import User, UserRole
from app.schemas.base_schema import ApiResponse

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
