"""Curriculum-centric DB Roadmap service (Cluster B Phase 4).

Key architectural rules:
  - NO manual refresh button, NO weekly batch job.
  - Synchronous rule engine (<100ms, zero LLM dependency) handles every learning event.
  - Significant changes (placement_completed, goal_updated, |Δband| >= 0.5, weakest skill change)
    refresh ai_narrative with a 10-minute debounce (deterministic Vietnamese fallback if AI unavailable).
  - Daily 00:05 VN worker rotates today_session_steps from persisted DB state.
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

from fastapi.encoders import jsonable_encoder
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

try:
    from zoneinfo import ZoneInfo

    _VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
except Exception:  # pragma: no cover
    _VN_TZ = timezone(timedelta(hours=7))

from app.core.exceptions import APIException
from app.models.roadmap import (
    RoadmapEvent,
    RoadmapTemplate,
    StudentRoadmap,
    StudentRoadmapUnit,
)
from app.repositories.roadmap_repository import roadmap_repo
from app.services.roadmap.roadmap_seeder import seed_roadmap_templates

logger = logging.getLogger(__name__)


def _to_json_safe(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Convert Decimal/UUID/datetime values so JSONB columns can serialize them."""
    if not payload:
        return {}
    return jsonable_encoder(payload)

AI_DEBOUNCE_SECONDS = 600  # 10 minutes
SIGNIFICANT_BAND_DELTA = 0.5
SIGNIFICANT_EVENTS = {"placement_completed", "goal_updated"}

SKILL_LABELS_VI = {
    "reading": "Reading",
    "listening": "Listening",
    "writing": "Writing",
    "speaking": "Speaking",
    "grammar": "Grammar",
    "vocabulary": "Vocabulary",
    "mixed": "Tổng hợp 4 kỹ năng",
}


def get_vn_now(now_vn: Optional[datetime] = None) -> datetime:
    if now_vn is None:
        return datetime.now(_VN_TZ)
    if now_vn.tzinfo is None:
        return now_vn.replace(tzinfo=_VN_TZ)
    return now_vn.astimezone(_VN_TZ)


def _round_half_band(val: float) -> float:
    clamped = max(0.0, min(9.0, float(val)))
    return round(clamped * 2.0) / 2.0


def _compute_estimated_weeks(
    current_band: float,
    target_band: float,
    daily_minutes: int,
    expected_exam_date: Optional[date] = None,
    today_vn: Optional[date] = None,
) -> int:
    ref_today = today_vn or get_vn_now().date()
    if expected_exam_date is not None and expected_exam_date > ref_today:
        days_left = (expected_exam_date - ref_today).days
        return max(1, math.ceil(days_left / 7.0))
    gap = max(0.5, target_band - current_band)
    pace_factor = max(0.6, min(2.0, 45.0 / max(15, daily_minutes)))
    return max(2, min(52, round(gap * 8.0 * pace_factor)))


class RoadmapService:
    def select_template_for_band(
        self, db: Session, current_band: float, target_band: float
    ) -> RoadmapTemplate:
        """Select the closest active band-range template (auto-seeding if DB empty)."""
        templates = roadmap_repo.list_active_templates(db)
        if not templates:
            seed_roadmap_templates(db)
            templates = roadmap_repo.list_active_templates(db)
        if not templates:
            raise APIException(
                status_code=500,
                code="ROADMAP_TEMPLATE_MISSING",
                message="Chưa có mẫu lộ trình trong hệ thống.",
            )

        for tpl in templates:
            if tpl.band_min <= current_band < tpl.band_max:
                return tpl
        # Fallback: pick template whose midpoint is closest to current_band
        return min(
            templates,
            key=lambda t: abs(((t.band_min + t.band_max) / 2.0) - current_band),
        )

    def collect_6_signals(self, db: Session, student_id: UUID) -> Dict[str, Any]:
        """Collect live 6-signal explainability data directly from PostgreSQL."""
        from sqlalchemy import desc, func

        from app.models.academic import ClassEnrollment
        from app.models.adaptive_quiz import AdaptiveQuizSession, AdaptiveSessionStatus
        from app.models.flashcard import FlashcardReview
        from app.models.pronunciation import PronunciationPractice
        from app.models.self_study import StudentMistake
        from app.models.streak import UserStreak
        from app.models.test import AttemptStatus, TestAttempt

        now_utc = datetime.now(timezone.utc)

        # Signal 1: IELTS exam scores
        exam_scores: Dict[str, Any] = {"latest_band": None, "attempt_count": 0, "weakest_skill": None}
        try:
            with db.begin_nested():
                attempt_rows = (
                    db.query(TestAttempt.band_score)
                    .filter(
                        TestAttempt.student_id == student_id,
                        TestAttempt.status.in_([AttemptStatus.GRADED, AttemptStatus.SUBMITTED]),
                        TestAttempt.deleted_at.is_(None),
                    )
                    .order_by(desc(TestAttempt.submitted_at))
                    .limit(5)
                    .all()
                )
                bands = [float(r[0]) for r in attempt_rows if r[0] is not None]
                exam_scores["attempt_count"] = len(attempt_rows)
                if bands:
                    exam_scores["latest_band"] = round(sum(bands) / len(bands), 1)
        except Exception:
            pass

        # Signal 2: Pronunciation AI
        pron_sig: Dict[str, Any] = {"avg_score": None, "practice_count": 0, "weak_phoneme": None}
        try:
            with db.begin_nested():
                p_row = (
                    db.query(
                        func.avg(PronunciationPractice.overall_score),
                        func.count(PronunciationPractice.id),
                    )
                    .filter(
                        PronunciationPractice.student_id == student_id,
                        PronunciationPractice.deleted_at.is_(None),
                    )
                    .first()
                )
                if p_row:
                    pron_sig["avg_score"] = round(float(p_row[0]), 1) if p_row[0] is not None else None
                    pron_sig["practice_count"] = int(p_row[1] or 0)
        except Exception:
            pass

        # Signal 3: Flashcards FSRS
        fc_sig: Dict[str, Any] = {"due_today": 0, "requeue_count": 0, "avg_stability": 0.0}
        try:
            with db.begin_nested():
                due = (
                    db.query(func.count(FlashcardReview.id))
                    .filter(
                        FlashcardReview.user_id == student_id,
                        FlashcardReview.deleted_at.is_(None),
                        (FlashcardReview.due_date <= now_utc) | (FlashcardReview.short_term_requeue.is_(True)),
                    )
                    .scalar()
                    or 0
                )
                requeue = (
                    db.query(func.count(FlashcardReview.id))
                    .filter(
                        FlashcardReview.user_id == student_id,
                        FlashcardReview.deleted_at.is_(None),
                        FlashcardReview.short_term_requeue.is_(True),
                    )
                    .scalar()
                    or 0
                )
                avg_s = (
                    db.query(func.avg(FlashcardReview.stability))
                    .filter(
                        FlashcardReview.user_id == student_id,
                        FlashcardReview.stability > 0,
                        FlashcardReview.deleted_at.is_(None),
                    )
                    .scalar()
                )
                fc_sig["due_today"] = int(due)
                fc_sig["requeue_count"] = int(requeue)
                fc_sig["avg_stability"] = round(float(avg_s), 2) if avg_s is not None else 0.0
        except Exception:
            pass

        # Signal 4: Adaptive Quiz CAT
        cat_sig: Dict[str, Any] = {"estimated_band": None, "theta": None, "skill_area": None}
        try:
            with db.begin_nested():
                cat_row = (
                    db.query(AdaptiveQuizSession)
                    .filter(
                        AdaptiveQuizSession.user_id == student_id,
                        AdaptiveQuizSession.status == AdaptiveSessionStatus.COMPLETED.value,
                        AdaptiveQuizSession.deleted_at.is_(None),
                    )
                    .order_by(desc(AdaptiveQuizSession.completed_at))
                    .first()
                )
                if cat_row:
                    cat_sig["estimated_band"] = (
                        float(cat_row.estimated_band) if cat_row.estimated_band is not None else None
                    )
                    theta_val = cat_row.theta_final if cat_row.theta_final is not None else cat_row.theta_current
                    cat_sig["theta"] = round(float(theta_val), 2) if theta_val is not None else None
                    cat_sig["skill_area"] = (
                        cat_row.skill_area.value if hasattr(cat_row.skill_area, "value") else str(cat_row.skill_area)
                    )
        except Exception:
            pass

        # Signal 5: Attendance & Streak
        att_sig: Dict[str, Any] = {"attendance_rate": None, "current_streak": 0}
        try:
            with db.begin_nested():
                enr = (
                    db.query(ClassEnrollment.attendance_rate)
                    .filter(
                        ClassEnrollment.student_id == student_id,
                        ClassEnrollment.deleted_at.is_(None),
                    )
                    .order_by(desc(ClassEnrollment.enrollment_date))
                    .first()
                )
                if enr and enr[0] is not None:
                    att_sig["attendance_rate"] = round(float(enr[0]), 1)
                st = (
                    db.query(UserStreak.current_streak)
                    .filter(
                        UserStreak.user_id == student_id,
                        UserStreak.deleted_at.is_(None),
                    )
                    .first()
                )
                if st and st[0] is not None:
                    att_sig["current_streak"] = int(st[0])
        except Exception:
            pass

        # Signal 6: Student Mistakes
        mis_sig: Dict[str, Any] = {"unresolved_count": 0, "top_skill": None}
        try:
            with db.begin_nested():
                m_rows = (
                    db.query(StudentMistake.skill, func.count(StudentMistake.id))
                    .filter(
                        StudentMistake.user_id == student_id,
                        StudentMistake.is_resolved.is_(False),
                        StudentMistake.deleted_at.is_(None),
                    )
                    .group_by(StudentMistake.skill)
                    .all()
                )
                if m_rows:
                    mis_sig["unresolved_count"] = sum(int(c) for _, c in m_rows)
                    mis_sig["top_skill"] = max(m_rows, key=lambda r: r[1])[0]
        except Exception:
            pass

        return {
            "exam_scores": exam_scores,
            "pronunciation": pron_sig,
            "flashcards": fc_sig,
            "adaptive_quiz": cat_sig,
            "attendance": att_sig,
            "mistakes": mis_sig,
        }

    def build_today_4_step_session(
        self,
        roadmap: StudentRoadmap,
        units: List[StudentRoadmapUnit],
        signals: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """Build ELSA-style 4-step daily guided session with signal-backed reasons."""
        fc = signals.get("flashcards") or {}
        mis = signals.get("mistakes") or {}
        pron = signals.get("pronunciation") or {}
        cat = signals.get("adaptive_quiz") or {}

        due_fc = int(fc.get("due_today") or 0)
        requeue_fc = int(fc.get("requeue_count") or 0)
        open_mistakes = int(mis.get("unresolved_count") or 0)
        top_mistake_skill = mis.get("top_skill") or roadmap.weakest_skill or "reading"
        pron_score = pron.get("avg_score")
        weak_skill = roadmap.weakest_skill or top_mistake_skill or "reading"
        weak_label = SKILL_LABELS_VI.get(weak_skill, weak_skill)

        next_unit = next(
            (u for u in units if u.status in ("available", "in_progress")),
            units[0] if units else None,
        )

        steps: List[Dict[str, Any]] = [
            {
                "id": "step-flashcard",
                "step_number": 1,
                "activity_type": "flashcard",
                "title": (
                    f"Ôn {due_fc} thẻ từ sắp quên"
                    if due_fc > 0
                    else "Làm quen 10 từ vựng học thuật mới"
                ),
                "reason_vi": (
                    f"Từ tín hiệu Flashcard: {due_fc} thẻ đến hạn"
                    + (f" ({requeue_fc} thẻ cần ôn sớm)." if requeue_fc > 0 else ".")
                    if due_fc > 0
                    else "Từ tín hiệu Flashcard: chưa có thẻ tồn đọng — củng cố thêm vốn từ mới."
                ),
                "signal_source": "flashcards",
                "duration_minutes": 10,
                "action_url": "/student/flashcards",
                "completed": False,
            },
            {
                "id": "step-mistake",
                "step_number": 2,
                "activity_type": "mistake_drill",
                "title": (
                    f"Sửa {min(5, open_mistakes)} lỗi sai {SKILL_LABELS_VI.get(top_mistake_skill, top_mistake_skill)}"
                    if open_mistakes > 0
                    else "Kiểm tra nhanh Sổ tay lỗi sai"
                ),
                "reason_vi": (
                    f"Từ tín hiệu Lỗi sai: bạn còn {open_mistakes} câu chưa sửa (nhiều nhất ở {SKILL_LABELS_VI.get(top_mistake_skill, top_mistake_skill)})."
                    if open_mistakes > 0
                    else "Từ tín hiệu Lỗi sai: sổ tay sạch lỗi — giữ vững thói quen rà soát."
                ),
                "signal_source": "mistakes",
                "duration_minutes": 10,
                "action_url": "/student/mistakes",
                "completed": False,
            },
            {
                "id": "step-unit",
                "step_number": 3,
                "activity_type": next_unit.activity_type if next_unit else "practice_test",
                "title": (
                    next_unit.title
                    if next_unit
                    else f"Luyện kỹ năng trọng tâm {weak_label}"
                ),
                "reason_vi": (
                    f"Từ tín hiệu CAT/Điểm thi: kỹ năng ưu tiên hiện tại là {weak_label}"
                    + (f" (CAT Band {cat['estimated_band']:.1f})." if cat.get("estimated_band") else ".")
                ),
                "signal_source": "adaptive_quiz",
                "duration_minutes": int(next_unit.estimated_minutes) if next_unit else 20,
                "action_url": next_unit.action_url if next_unit else "/student/tests",
                "completed": False,
            },
            {
                "id": "step-pronunciation",
                "step_number": 4,
                "activity_type": "pronunciation",
                "title": "Luyện phát âm AI (5 phút phản xạ)",
                "reason_vi": (
                    f"Từ tín hiệu Phát âm: điểm trung bình {pron_score:.0f}/100 — luyện đều giúp tăng độ rõ âm."
                    if pron_score is not None
                    else "Từ tín hiệu Phát âm: bắt đầu 1 bài luyện ngắn để AI đo chuẩn âm vị."
                ),
                "signal_source": "pronunciation",
                "duration_minutes": 5,
                "action_url": "/student/pronunciation",
                "completed": False,
            },
        ]
        return steps

    def _build_deterministic_narrative(
        self,
        roadmap: StudentRoadmap,
        signals: Dict[str, Any],
        reason_vi: str,
    ) -> str:
        weak = SKILL_LABELS_VI.get(roadmap.weakest_skill or "reading", "Reading")
        due_fc = int((signals.get("flashcards") or {}).get("due_today") or 0)
        mistakes = int((signals.get("mistakes") or {}).get("unresolved_count") or 0)
        return (
            f"Lộ trình từ Band {roadmap.current_band:.1f} lên Band {roadmap.target_band:.1f} "
            f"(dự kiến {roadmap.estimated_weeks} tuần, {roadmap.daily_study_minutes} phút/ngày). "
            f"Ưu tiên số 1 hiện tại: {weak}. Hôm nay bạn có {due_fc} thẻ từ cần ôn và "
            f"{mistakes} câu sai chưa sửa. ({reason_vi})"
        )

    def _instantiate_units_from_template(
        self,
        db: Session,
        roadmap: StudentRoadmap,
        template: RoadmapTemplate,
    ) -> List[StudentRoadmapUnit]:
        tpl_units = roadmap_repo.get_template_units(db, template.id)
        created: List[StudentRoadmapUnit] = []
        for tu in tpl_units:
            status = "available" if tu.stage_number == 1 else "locked"
            unit = StudentRoadmapUnit(
                roadmap_id=roadmap.id,
                template_unit_id=tu.id,
                stage_number=tu.stage_number,
                stage_title=tu.stage_title,
                unit_order=tu.unit_order,
                title=tu.title,
                description=tu.description,
                skill=tu.skill,
                activity_type=tu.activity_type,
                estimated_minutes=tu.estimated_minutes,
                action_url=tu.target_action_url,
                resource_ref_id=tu.resource_ref_id,
                is_checkpoint=tu.is_checkpoint,
                status=status,
            )
            db.add(unit)
            created.append(unit)
        db.flush()
        return created

    def _recalculate_progress(
        self, roadmap: StudentRoadmap, units: List[StudentRoadmapUnit]
    ) -> None:
        if not units:
            roadmap.completion_pct = 0.0
            roadmap.current_stage = 1
            return
        done_count = sum(1 for u in units if u.status == "completed")
        roadmap.completion_pct = round((done_count / len(units)) * 100.0, 1)

        stages = sorted({u.stage_number for u in units})
        active_stage = stages[-1]
        for st in stages:
            st_units = [u for u in units if u.stage_number == st]
            if any(u.status != "completed" for u in st_units):
                active_stage = st
                break
        roadmap.current_stage = active_stage

    def _unlock_next_stage_if_ready(
        self, units: List[StudentRoadmapUnit]
    ) -> Optional[int]:
        stages = sorted({u.stage_number for u in units})
        for idx, st in enumerate(stages[:-1]):
            st_units = [u for u in units if u.stage_number == st]
            checkpoint_done = any(u.is_checkpoint and u.status == "completed" for u in st_units)
            all_done = st_units and all(u.status == "completed" for u in st_units)
            if checkpoint_done or all_done:
                next_st = stages[idx + 1]
                unlocked_any = False
                for nu in units:
                    if nu.stage_number == next_st and nu.status == "locked":
                        nu.status = "available"
                        unlocked_any = True
                if unlocked_any:
                    return next_st
        return None

    def get_or_create_student_roadmap(
        self,
        db: Session,
        student_id: UUID,
        now_vn: Optional[datetime] = None,
    ) -> Tuple[StudentRoadmap, List[StudentRoadmapUnit], List[RoadmapEvent]]:
        current_vn = get_vn_now(now_vn)
        today_vn = current_vn.date()

        roadmap = roadmap_repo.get_student_roadmap(db, student_id)
        signals = self.collect_6_signals(db, student_id)

        if roadmap is None:
            cat_band = (signals.get("adaptive_quiz") or {}).get("estimated_band")
            exam_band = (signals.get("exam_scores") or {}).get("latest_band")
            start_band = _round_half_band(cat_band or exam_band or 4.5)
            target_band = _round_half_band(max(start_band + 1.0, 6.5))
            weak_skill = (signals.get("mistakes") or {}).get("top_skill") or "reading"
            tpl = self.select_template_for_band(db, start_band, target_band)
            est_weeks = _compute_estimated_weeks(start_band, target_band, 45, None, today_vn)

            roadmap = StudentRoadmap(
                student_id=student_id,
                template_id=tpl.id,
                current_band=start_band,
                target_band=target_band,
                weakest_skill=weak_skill,
                daily_study_minutes=45,
                estimated_weeks=est_weeks,
                current_stage=1,
                completion_pct=0.0,
                signals_snapshot=signals,
                last_event_at=current_vn.astimezone(timezone.utc),
            )
            roadmap_repo.create_student_roadmap(db, roadmap)
            units = self._instantiate_units_from_template(db, roadmap, tpl)
            roadmap.today_session_date = today_vn
            roadmap.today_session_steps = self.build_today_4_step_session(roadmap, units, signals)
            roadmap.ai_narrative = self._build_deterministic_narrative(
                roadmap, signals, "Khởi tạo lộ trình tự động"
            )
            # Keep ai_narrative_updated_at=None on initial creation so the first
            # placement_completed event is never blocked by the 10-minute debounce.
            roadmap.ai_narrative_updated_at = None
            roadmap_repo.create_event(
                db,
                RoadmapEvent(
                    roadmap_id=roadmap.id,
                    student_id=student_id,
                    event_type="roadmap_initialized",
                    summary_vi=(
                        f"Khởi tạo tự động {tpl.title} dựa trên năng lực hiện tại Band {start_band:.1f}."
                    ),
                    triggered_ai=False,
                    payload={"template_code": tpl.code},
                ),
            )
            try:
                db.commit()
                db.refresh(roadmap)
            except IntegrityError:
                db.rollback()
                roadmap = roadmap_repo.get_student_roadmap(db, student_id)
                units = roadmap_repo.get_roadmap_units(db, roadmap.id) if roadmap else []
        else:
            units = roadmap_repo.get_roadmap_units(db, roadmap.id)
            roadmap.signals_snapshot = signals
            if roadmap.today_session_date != today_vn or not roadmap.today_session_steps:
                roadmap.today_session_date = today_vn
                roadmap.today_session_steps = self.build_today_4_step_session(roadmap, units, signals)
            db.commit()

        events = roadmap_repo.list_recent_events(db, roadmap.id, limit=15)
        return roadmap, units, events

    def record_learning_event(
        self,
        db: Session,
        student_id: UUID,
        event_type: str,
        payload: Optional[Dict[str, Any]] = None,
        now_vn: Optional[datetime] = None,
    ) -> StudentRoadmap:
        """Synchronous event-driven rule engine (<100ms, zero LLM blocking)."""
        data = _to_json_safe(payload)
        try:
            current_vn = get_vn_now(now_vn)
            now_utc = current_vn.astimezone(timezone.utc)
            time_label = current_vn.strftime("%H:%M")

            roadmap, units, _ = self.get_or_create_student_roadmap(db, student_id, now_vn=current_vn)
            old_band = float(roadmap.current_band)
            old_weak = roadmap.weakest_skill
            delta_band: Optional[float] = None
            summary_vi = f"Cập nhật lúc {time_label} hôm nay từ hoạt động học tập ({event_type})."

            if "estimated_band" in data and data["estimated_band"] is not None:
                new_band = _round_half_band(float(data["estimated_band"]))
                delta_band = round(new_band - old_band, 1)
                roadmap.current_band = new_band

            if "weakest_skill" in data and data["weakest_skill"]:
                roadmap.weakest_skill = str(data["weakest_skill"])

            # Auto-check matching daily step (shallow copy dicts for JSONB dirty tracking)
            steps = [dict(st) for st in (roadmap.today_session_steps or [])]
            step_map = {
                "flashcard_completed": "flashcard",
                "mistake_resolved": "mistake_drill",
                "pronunciation_completed": "pronunciation",
                "exam_graded": "practice_test",
                "cat_checkpoint": "cat_checkpoint",
            }
            matched_activity = step_map.get(event_type)
            if matched_activity:
                for st in steps:
                    if st.get("activity_type") == matched_activity or (
                        matched_activity == "cat_checkpoint" and st.get("id") == "step-unit"
                    ):
                        st["completed"] = True
                roadmap.today_session_steps = steps

            # Complete matching unit & unlock next stage when checkpoint / stage done
            unlocked_stage: Optional[int] = None
            template_swapped = False
            if event_type in {"placement_completed", "cat_checkpoint"}:
                new_tpl = self.select_template_for_band(db, roadmap.current_band, roadmap.target_band)
                if event_type == "placement_completed" and new_tpl.id != roadmap.template_id:
                    roadmap.template_id = new_tpl.id
                    roadmap_repo.soft_delete_units(db, roadmap.id)
                    units = self._instantiate_units_from_template(db, roadmap, new_tpl)
                    template_swapped = True
                elif event_type == "cat_checkpoint":
                    for u in units:
                        if u.is_checkpoint and u.status in ("available", "in_progress"):
                            u.status = "completed"
                            u.completed_at = now_utc
                            u.evidence = {"event_type": event_type, "band": float(roadmap.current_band)}
                            break
                unlocked_stage = self._unlock_next_stage_if_ready(units)
                if event_type == "placement_completed":
                    summary_vi = (
                        f"Cập nhật lúc {time_label} hôm nay vì bạn hoàn thành Kiểm tra xếp lớp "
                        f"(Band {roadmap.current_band:.1f}) — đã đồng bộ lộ trình phù hợp."
                    )
                else:
                    summary_vi = (
                        f"Cập nhật lúc {time_label} hôm nay vì bạn đạt Band {roadmap.current_band:.1f} "
                        f"ở bài đánh giá CAT"
                        + (f" — đã mở Chặng {unlocked_stage}." if unlocked_stage else ".")
                    )
            elif event_type == "exam_graded":
                summary_vi = (
                    f"Cập nhật lúc {time_label} hôm nay vì bài thi IELTS vừa được chấm"
                    + (f" (Band {roadmap.current_band:.1f})." if delta_band is not None else ".")
                )
            elif event_type == "flashcard_completed":
                summary_vi = f"Cập nhật lúc {time_label} hôm nay: đã hoàn thành bước ôn từ vựng Flashcard."
            elif event_type == "mistake_resolved":
                summary_vi = f"Cập nhật lúc {time_label} hôm nay: đã sửa thêm câu sai trong Sổ tay lỗi sai."
            elif event_type == "pronunciation_completed":
                summary_vi = f"Cập nhật lúc {time_label} hôm nay: đã hoàn thành bài luyện phát âm AI."
            elif event_type == "goal_updated":
                summary_vi = (
                    f"Cập nhật lúc {time_label} hôm nay vì bạn thay đổi mục tiêu lên Band "
                    f"{roadmap.target_band:.1f} ({roadmap.daily_study_minutes} phút/ngày)."
                )

            roadmap.estimated_weeks = _compute_estimated_weeks(
                roadmap.current_band,
                roadmap.target_band,
                roadmap.daily_study_minutes,
                roadmap.expected_exam_date,
                current_vn.date(),
            )
            self._recalculate_progress(roadmap, units)
            signals = self.collect_6_signals(db, student_id)
            roadmap.signals_snapshot = signals
            if template_swapped:
                roadmap.today_session_date = current_vn.date()
                roadmap.today_session_steps = self.build_today_4_step_session(roadmap, units, signals)
            roadmap.last_event_at = now_utc

            # Significant-change AI narrative update with 10-minute debounce
            weak_changed = roadmap.weakest_skill != old_weak and roadmap.weakest_skill is not None
            band_jumped = delta_band is not None and abs(delta_band) >= SIGNIFICANT_BAND_DELTA
            is_significant = (event_type in SIGNIFICANT_EVENTS) or band_jumped or weak_changed

            triggered_ai = False
            if is_significant:
                last_ai = roadmap.ai_narrative_updated_at
                if last_ai is not None and last_ai.tzinfo is None:
                    last_ai = last_ai.replace(tzinfo=timezone.utc)
                elapsed = (now_utc - last_ai).total_seconds() if last_ai else AI_DEBOUNCE_SECONDS + 1
                if elapsed >= AI_DEBOUNCE_SECONDS:
                    triggered_ai = True
                    roadmap.ai_narrative = self._build_deterministic_narrative(
                        roadmap, signals, summary_vi
                    )
                    roadmap.ai_narrative_updated_at = now_utc

            roadmap_repo.create_event(
                db,
                RoadmapEvent(
                    roadmap_id=roadmap.id,
                    student_id=student_id,
                    event_type=event_type,
                    summary_vi=summary_vi,
                    delta_band=delta_band,
                    triggered_ai=triggered_ai,
                    payload=data,
                ),
            )
            db.commit()
            db.refresh(roadmap)
            return roadmap
        except Exception:
            db.rollback()
            logger.exception(
                "record_learning_event failed (event_type=%s, student_id=%s)",
                event_type,
                student_id,
            )
            raise

    def complete_daily_step(
        self, db: Session, student_id: UUID, step_id: str
    ) -> StudentRoadmap:
        roadmap, _, _ = self.get_or_create_student_roadmap(db, student_id)
        steps = list(roadmap.today_session_steps or [])
        found = False
        step_title = step_id
        for st in steps:
            if st.get("id") == step_id:
                st["completed"] = True
                step_title = st.get("title", step_id)
                found = True
                break
        if not found:
            raise APIException(
                status_code=404,
                code="ROADMAP_STEP_NOT_FOUND",
                message="Không tìm thấy bước học hôm nay.",
            )
        roadmap.today_session_steps = steps
        roadmap.last_event_at = datetime.now(timezone.utc)
        roadmap_repo.create_event(
            db,
            RoadmapEvent(
                roadmap_id=roadmap.id,
                student_id=student_id,
                event_type="daily_step_completed",
                summary_vi=f"Đã hoàn thành bước hôm nay: {step_title}.",
                triggered_ai=False,
                payload={"step_id": step_id},
            ),
        )
        db.commit()
        db.refresh(roadmap)
        return roadmap

    def complete_unit(
        self, db: Session, student_id: UUID, unit_id: UUID
    ) -> StudentRoadmap:
        roadmap, units, _ = self.get_or_create_student_roadmap(db, student_id)
        unit = roadmap_repo.get_unit_by_id_and_roadmap(db, unit_id, roadmap.id)
        if not unit:
            raise APIException(
                status_code=404,
                code="ROADMAP_UNIT_NOT_FOUND",
                message="Không tìm thấy bài học trong lộ trình.",
            )
        if unit.status == "locked":
            raise APIException(
                status_code=400,
                code="ROADMAP_UNIT_LOCKED",
                message="Hãy hoàn thành chặng trước để mở khóa bài học này.",
            )
        now_utc = datetime.now(timezone.utc)
        unit.status = "completed"
        unit.completed_at = now_utc
        unlocked_stage = self._unlock_next_stage_if_ready(units)
        self._recalculate_progress(roadmap, units)
        roadmap.last_event_at = now_utc

        msg = f"Đã hoàn thành \"{unit.title}\""
        if unlocked_stage:
            msg += f" — mở khóa Chặng {unlocked_stage}!"
        roadmap_repo.create_event(
            db,
            RoadmapEvent(
                roadmap_id=roadmap.id,
                student_id=student_id,
                event_type="unit_completed",
                summary_vi=msg,
                triggered_ai=False,
                payload={"unit_id": str(unit.id), "unlocked_stage": unlocked_stage},
            ),
        )
        db.commit()
        db.refresh(roadmap)
        return roadmap

    def update_goal(
        self,
        db: Session,
        student_id: UUID,
        target_band: Optional[float] = None,
        expected_exam_date: Optional[date] = None,
        daily_study_minutes: Optional[int] = None,
    ) -> StudentRoadmap:
        roadmap, _, _ = self.get_or_create_student_roadmap(db, student_id)
        if target_band is not None:
            roadmap.target_band = _round_half_band(target_band)
        if expected_exam_date is not None:
            roadmap.expected_exam_date = expected_exam_date
        if daily_study_minutes is not None:
            roadmap.daily_study_minutes = max(15, min(240, int(daily_study_minutes)))
        db.flush()
        return self.record_learning_event(
            db,
            student_id,
            "goal_updated",
            payload={
                "target_band": roadmap.target_band,
                "daily_study_minutes": roadmap.daily_study_minutes,
            },
        )

    def refresh_daily_sessions_for_active_roadmaps(
        self, db: Session, now_vn: Optional[datetime] = None
    ) -> Dict[str, int]:
        """Daily 00:05 VN worker helper: regenerate today's 4-step session from DB state."""
        current_vn = get_vn_now(now_vn)
        if current_vn.hour == 0 and current_vn.minute < 5:
            return {"refreshed_count": 0}
        today_vn = current_vn.date()
        stale = roadmap_repo.list_stale_daily_roadmaps(db, today_vn=today_vn, limit=200)
        refreshed = 0
        for rm in stale:
            try:
                units = roadmap_repo.get_roadmap_units(db, rm.id)
                signals = self.collect_6_signals(db, rm.student_id)
                rm.signals_snapshot = signals
                rm.today_session_date = today_vn
                rm.today_session_steps = self.build_today_4_step_session(rm, units, signals)
                refreshed += 1
            except Exception as exc:
                logger.warning("Failed refreshing daily roadmap %s: %s", rm.id, exc)
        if refreshed > 0:
            db.commit()
        return {"refreshed_count": refreshed}


roadmap_service = RoadmapService()
