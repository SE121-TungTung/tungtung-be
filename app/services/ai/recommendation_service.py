import json
import httpx
import asyncio
import logging
import time
from datetime import datetime, timezone
from uuid import UUID
from typing import Dict, List, Any, Optional

from sqlalchemy.orm import Session
from sqlalchemy import func, desc

from app.models.academic import ClassEnrollment, Class, Course, CourseLevel, CourseStatus
from app.models.session_attendance import ClassSession
from app.models.test import TestAttempt, TestResponse, QuestionBank, AttemptStatus, Test, SkillArea, DifficultyLevel, ContentStatus, TestQuestion
from app.models.user import User
from app.models.recommendation import RecommendationLog
from app.core.config import settings
from app.core.redis import redis_manager
from app.core.exceptions import APIException
from app.core.metrics import record_ai_call
from app.services.ai.recommendation_circuit_breaker import (
    build_httpx_timeout,
    recommendation_cb,
)

logger = logging.getLogger(__name__)


class RecommendationService:
    """
    Production recommendation service — no mock fallback.
    Calls tungtung-recommendation AI service for real ML inference + LLM generation.
    """

    CANONICAL_SKILLS = ("reading", "listening", "writing", "speaking")

    # ─── Data Aggregation Queries ─────────────────────────────────────

    @staticmethod
    def _round_to_half(score: float) -> float:
        clamped = max(0.0, min(9.0, float(score)))
        return round(clamped * 2) / 2

    @classmethod
    def _extract_canonical_breakdown_scores(cls, skill_breakdown: Any) -> Dict[str, float]:
        if not isinstance(skill_breakdown, dict):
            return {}
        extracted: Dict[str, float] = {}
        for skill in cls.CANONICAL_SKILLS:
            info = skill_breakdown.get(skill)
            if not isinstance(info, dict):
                continue
            raw_band = info.get("band")
            if isinstance(raw_band, (int, float)) and not isinstance(raw_band, bool) and float(raw_band) > 0:
                extracted[skill] = round(float(raw_band), 2)
        return extracted

    @classmethod
    def _is_anomalous_band_payload(cls, payload: Any) -> bool:
        """Pure check (no DB access) for implausibly low cached predicted_band."""
        if not isinstance(payload, dict):
            return False
        skill_scores = payload.get("skill_scores")
        predicted_band = payload.get("predicted_band")
        if not isinstance(skill_scores, dict):
            return False
        if not isinstance(predicted_band, (int, float)) or isinstance(predicted_band, bool):
            return False
        positive_vals = [
            float(v)
            for v in skill_scores.values()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > 0
        ]
        if not positive_vals:
            return False
        avg = sum(positive_vals) / len(positive_vals)
        min_plausible = cls._round_to_half(max(0.0, avg - 0.5))
        return float(predicted_band) < min_plausible

    def _has_student_band_data(self, db: Session, student_id: UUID) -> bool:
        if self.get_student_skill_scores(db, student_id):
            return True
        try:
            from app.models.adaptive_quiz import AdaptiveQuizSession, AdaptiveSessionStatus

            row = (
                db.query(AdaptiveQuizSession.estimated_band)
                .filter(
                    AdaptiveQuizSession.user_id == student_id,
                    AdaptiveQuizSession.status == AdaptiveSessionStatus.COMPLETED.value,
                    AdaptiveQuizSession.estimated_band.isnot(None),
                    AdaptiveQuizSession.deleted_at.is_(None),
                )
                .first()
            )
            return (
                bool(row[0] is not None and (isinstance(row[0], (int, float)) or hasattr(row[0], "__float__")))
                if row is not None
                else False
            )
        except Exception:
            return False

    @staticmethod
    def _is_empty_onboarding_payload(payload: Any) -> bool:
        if not isinstance(payload, dict):
            return True
        if payload.get("recommendation_type") == "onboarding":
            return True
        learning_path = payload.get("learning_path")
        milestones = learning_path.get("milestones") if isinstance(learning_path, dict) else None
        return not milestones

    def _compute_attempt_skill_scores(self, db: Session, student_id: UUID) -> List[Dict[str, Any]]:
        """
        Compute normalized Band scores (0-9) per (attempt_id, skill), ordered newest first.
        Includes GRADED attempts and SUBMITTED attempts that already have AI/teacher band scores.
        """
        rows = (
            db.query(
                TestAttempt.id.label("attempt_id"),
                TestAttempt.submitted_at,
                TestAttempt.band_score.label("attempt_band_score"),
                QuestionBank.skill_area,
                TestResponse.teacher_band_score,
                TestResponse.ai_band_score,
                TestResponse.band_score,
                TestResponse.points_earned,
                TestResponse.auto_graded,
                TestQuestion.points.label("max_points"),
            )
            .select_from(TestResponse)
            .join(TestAttempt, TestAttempt.id == TestResponse.attempt_id)
            .join(QuestionBank, QuestionBank.id == TestResponse.question_id)
            .outerjoin(
                TestQuestion,
                (TestQuestion.test_id == TestAttempt.test_id)
                & (TestQuestion.question_id == TestResponse.question_id),
            )
            .filter(
                TestAttempt.student_id == student_id,
                TestAttempt.status.in_([AttemptStatus.GRADED, AttemptStatus.SUBMITTED]),
                TestAttempt.deleted_at.is_(None),
            )
            .order_by(desc(TestAttempt.submitted_at))
            .all()
        )

        grouped: Dict[tuple, Dict[str, Any]] = {}
        attempt_skills: Dict[Any, set] = {}

        for r in rows:
            skill = r.skill_area.value if hasattr(r.skill_area, "value") else str(r.skill_area)
            key = (r.attempt_id, skill)
            attempt_skills.setdefault(r.attempt_id, set()).add(skill)

            bucket = grouped.setdefault(
                key,
                {
                    "attempt_id": r.attempt_id,
                    "submitted_at": r.submitted_at,
                    "attempt_band_score": r.attempt_band_score,
                    "skill": skill,
                    "manual_items": [],  # (band, weight)
                    "auto_earned": 0.0,
                    "auto_max": 0.0,
                    "has_auto": False,
                },
            )
            weight = float(r.max_points) if r.max_points is not None and float(r.max_points) > 0 else 1.0

            manual_band = r.teacher_band_score
            if manual_band is None:
                manual_band = r.ai_band_score
            if manual_band is None:
                manual_band = r.band_score

            if manual_band is not None:
                bucket["manual_items"].append((float(manual_band), weight))
            elif r.auto_graded:
                bucket["has_auto"] = True
                bucket["auto_earned"] += float(r.points_earned or 0.0)
                bucket["auto_max"] += weight

        results: List[Dict[str, Any]] = []
        for bucket in grouped.values():
            score: Optional[float] = None
            if bucket["manual_items"]:
                total_weight = sum(w for _, w in bucket["manual_items"])
                if total_weight > 0:
                    weighted = sum(b * w for b, w in bucket["manual_items"]) / total_weight
                    score = round(max(0.0, min(9.0, weighted)), 2)
            elif bucket["has_auto"] and bucket["auto_max"] > 0:
                if (
                    len(attempt_skills.get(bucket["attempt_id"], set())) == 1
                    and bucket["attempt_band_score"] is not None
                ):
                    score = self._round_to_half(float(bucket["attempt_band_score"]))
                else:
                    pct = bucket["auto_earned"] / bucket["auto_max"]
                    score = self._round_to_half(pct * 9.0)

            if score is None:
                continue

            results.append(
                {
                    "attempt_id": bucket["attempt_id"],
                    "submitted_at": bucket["submitted_at"],
                    "skill": bucket["skill"],
                    "score": score,
                }
            )

        return results

    def get_student_skill_scores(self, db: Session, student_id: UUID) -> Dict[str, float]:
        """
        Query 3 bài test gần nhất PER SKILL (bao gồm bài GRADED và bài SUBMITTED đã có điểm AI/GV), tính trung bình.
        """
        attempt_skill_entries = self._compute_attempt_skill_scores(db, student_id)
        skill_history: Dict[str, List[float]] = {}
        for entry in attempt_skill_entries:
            skill = entry["skill"]
            skill_history.setdefault(skill, [])
            if len(skill_history[skill]) < 3:
                skill_history[skill].append(float(entry["score"]))

        return {
            skill: round(sum(scores) / len(scores), 2)
            for skill, scores in skill_history.items()
            if scores
        }

    def get_student_enrollment_data(self, db: Session, student_id: UUID) -> Dict[str, Any]:
        """
        Query enrollment info: attendance_rate, days_enrolled, course_level, start_date
        """
        enrollment = db.query(
            ClassEnrollment.attendance_rate,
            ClassEnrollment.enrollment_date,
            Class.start_date,
            Course.level
        ).select_from(ClassEnrollment)\
         .join(Class, Class.id == ClassEnrollment.class_id)\
         .join(Course, Course.id == Class.course_id)\
         .filter(ClassEnrollment.student_id == student_id)\
         .order_by(desc(ClassEnrollment.enrollment_date))\
         .first()

        if not enrollment:
            return {}

        days_enrolled = 0
        if enrollment.enrollment_date:
            now = datetime.now(enrollment.enrollment_date.tzinfo) if enrollment.enrollment_date.tzinfo else datetime.now(timezone.utc)
            days_enrolled = (now - enrollment.enrollment_date).days

        course_level_str = enrollment.level.value if hasattr(enrollment.level, 'value') else str(enrollment.level)

        return {
            "attendance_rate": float(enrollment.attendance_rate) if enrollment.attendance_rate else 0.0,
            "days_enrolled": days_enrolled,
            "course_level": course_level_str,
            "start_date": enrollment.start_date.isoformat() if enrollment.start_date else None
        }

    def get_student_target(self, db: Session, student_id: UUID) -> Dict[str, Any]:
        """
        Lấy target_band từ users.preferences JSONB
        """
        user = db.query(User).filter(User.id == student_id).first()
        if not user or not user.preferences:
            return {}
        
        prefs = user.preferences
        return {
            "target_band": prefs.get("target_band"),
            "target_cefr": prefs.get("target_cefr"),
            "expected_exam_date": prefs.get("expected_exam_date"),
            "daily_study_minutes": prefs.get("daily_study_minutes", 45),
        }

    def get_days_since_last_activity(self, db: Session, student_id: UUID) -> int:
        """
        Tính số ngày kể từ lần cuối student có hoạt động học tập bất kỳ:
        test, điểm danh, flashcard, phát âm, sổ tay lỗi sai hoặc streak.
        """
        from app.models.session_attendance import AttendanceRecord
        from app.models.flashcard import FlashcardReview
        from app.models.pronunciation import PronunciationPractice
        from app.models.self_study import StudentMistake
        from app.models.streak import UserStreak

        times: List[datetime] = []

        for val in (
            db.query(func.max(TestAttempt.submitted_at)).filter(TestAttempt.student_id == student_id).scalar(),
            db.query(func.max(AttendanceRecord.check_in_time)).filter(AttendanceRecord.student_id == student_id).scalar(),
            db.query(func.max(FlashcardReview.updated_at)).filter(FlashcardReview.user_id == student_id, FlashcardReview.deleted_at.is_(None)).scalar(),
            db.query(func.max(PronunciationPractice.created_at)).filter(PronunciationPractice.student_id == student_id, PronunciationPractice.deleted_at.is_(None)).scalar(),
            db.query(func.max(StudentMistake.updated_at)).filter(StudentMistake.user_id == student_id, StudentMistake.deleted_at.is_(None)).scalar(),
        ):
            if val is not None:
                if val.tzinfo is None:
                    val = val.replace(tzinfo=timezone.utc)
                times.append(val)

        streak_row = db.query(UserStreak.last_active_date).filter(UserStreak.user_id == student_id, UserStreak.deleted_at.is_(None)).first()
        if streak_row and streak_row[0]:
            times.append(datetime.combine(streak_row[0], datetime.min.time(), tzinfo=timezone.utc))

        if not times:
            return -1

        last_activity = max(times)
        now = datetime.now(timezone.utc)
        return max(0, (now - last_activity).days)

    @staticmethod
    def _band_to_cefr(band: Optional[float]) -> str:
        if band is None:
            return "N/A"
        if band >= 8.5:
            return "C2"
        if band >= 7.0:
            return "C1"
        if band >= 5.5:
            return "B2"
        if band >= 4.0:
            return "B1"
        if band >= 3.0:
            return "A2"
        return "A1"

    def get_student_learning_signals(self, db: Session, student_id: UUID, weakest_skill: str = "unknown") -> Dict[str, Any]:
        """Gom tín hiệu học tập thật từ 6 nguồn để cá nhân hóa gợi ý & lộ trình."""
        from app.models.adaptive_quiz import AdaptiveQuizSession, AdaptiveSessionStatus
        from app.models.flashcard import FlashcardDeck, FlashcardReview
        from app.models.pronunciation import PronunciationPhonemeMastery, PronunciationPractice
        from app.models.self_study import StudentMistake
        from app.models.streak import UserStreak
        from app.models.test import TestSection

        # 1. Adaptive Quiz baseline
        adaptive_row = (
            db.query(AdaptiveQuizSession)
            .filter(
                AdaptiveQuizSession.user_id == student_id,
                AdaptiveQuizSession.status == AdaptiveSessionStatus.COMPLETED.value,
                AdaptiveQuizSession.deleted_at.is_(None),
            )
            .order_by(desc(AdaptiveQuizSession.completed_at))
            .first()
        )
        adaptive_signal = (
            {
                "estimated_band": float(adaptive_row.estimated_band) if adaptive_row.estimated_band is not None else None,
                "theta": float(adaptive_row.theta_final) if adaptive_row.theta_final is not None else float(adaptive_row.theta_current),
                "skill_area": adaptive_row.skill_area.value if hasattr(adaptive_row.skill_area, "value") else (str(adaptive_row.skill_area) if adaptive_row.skill_area else None),
                "skill_breakdown": adaptive_row.skill_breakdown if isinstance(adaptive_row.skill_breakdown, dict) else None,
            }
            if adaptive_row
            else None
        )

        # 2. Student Mistakes
        unresolved_rows = (
            db.query(StudentMistake.skill, func.count(StudentMistake.id))
            .filter(
                StudentMistake.user_id == student_id,
                StudentMistake.is_resolved.is_(False),
                StudentMistake.deleted_at.is_(None),
            )
            .group_by(StudentMistake.skill)
            .all()
        )
        unresolved_total = sum(int(cnt) for _, cnt in unresolved_rows)
        top_mistake_skill = max(unresolved_rows, key=lambda r: r[1])[0] if unresolved_rows else None

        # 3. Flashcards FSRS
        now_utc = datetime.now(timezone.utc)
        due_cards = (
            db.query(func.count(FlashcardReview.id))
            .filter(
                FlashcardReview.user_id == student_id,
                FlashcardReview.due_date <= now_utc,
                FlashcardReview.deleted_at.is_(None),
            )
            .scalar()
            or 0
        )
        suggested_decks_rows = (
            db.query(FlashcardDeck)
            .filter(FlashcardDeck.deleted_at.is_(None), FlashcardDeck.is_public.is_(True))
            .order_by(desc(FlashcardDeck.card_count))
            .limit(2)
            .all()
        )
        suggested_decks = [
            {
                "id": str(d.id),
                "title": d.title,
                "card_count": int(d.card_count or 0),
                "level": d.level.value if hasattr(d.level, "value") else (str(d.level) if d.level else None),
                "topic_tag": d.topic_tag.value if hasattr(d.topic_tag, "value") else (str(d.topic_tag) if d.topic_tag else None),
            }
            for d in suggested_decks_rows
        ]

        # 4. Pronunciation
        pron_avg_val = (
            db.query(func.avg(PronunciationPractice.overall_score))
            .filter(PronunciationPractice.student_id == student_id, PronunciationPractice.deleted_at.is_(None))
            .scalar()
        )
        weak_ph_rows = (
            db.query(PronunciationPhonemeMastery.phoneme, PronunciationPhonemeMastery.avg_score_7d)
            .filter(
                PronunciationPhonemeMastery.student_id == student_id,
                PronunciationPhonemeMastery.deleted_at.is_(None),
            )
            .order_by(PronunciationPhonemeMastery.avg_score_7d.asc().nullslast())
            .limit(3)
            .all()
        )
        weak_phonemes = [
            {"phoneme": p, "avg_score": round(float(sc), 1) if sc is not None else None}
            for p, sc in weak_ph_rows
        ]

        # 5. Streak
        streak_obj = (
            db.query(UserStreak)
            .filter(UserStreak.user_id == student_id, UserStreak.deleted_at.is_(None))
            .first()
        )

        # 6. Concrete Suggested Tests (with title & duration)
        skill_map = {
            "reading": SkillArea.READING,
            "listening": SkillArea.LISTENING,
            "writing": SkillArea.WRITING,
            "speaking": SkillArea.SPEAKING,
        }
        attempted_subq = db.query(TestAttempt.test_id).filter(TestAttempt.student_id == student_id).subquery()
        test_query = (
            db.query(Test)
            .filter(
                Test.deleted_at.is_(None),
                Test.status.in_(["published", "active"]),
                ~Test.id.in_(attempted_subq),
            )
        )
        if weakest_skill in skill_map:
            skill_tests = (
                test_query.join(TestSection, TestSection.test_id == Test.id)
                .filter(TestSection.skill_area == skill_map[weakest_skill])
                .distinct()
                .limit(3)
                .all()
            )
        else:
            skill_tests = []
        if not skill_tests:
            skill_tests = test_query.limit(3).all()

        suggested_tests = [
            {
                "id": str(t.id),
                "title": t.title,
                "time_limit_minutes": t.time_limit_minutes,
                "skill_area": weakest_skill if weakest_skill in skill_map else None,
            }
            for t in skill_tests
        ]

        return {
            "adaptive_quiz": adaptive_signal,
            "mistakes": {
                "unresolved_count": int(unresolved_total),
                "top_skill": top_mistake_skill,
            },
            "flashcards": {
                "due_today": int(due_cards),
                "suggested_decks": suggested_decks,
            },
            "pronunciation": {
                "average_score": round(float(pron_avg_val), 1) if pron_avg_val is not None else None,
                "weak_phonemes": weak_phonemes,
            },
            "streak": {
                "current_streak": int(streak_obj.current_streak) if streak_obj else 0,
                "longest_streak": int(streak_obj.longest_streak) if streak_obj else 0,
            },
            "suggested_tests": suggested_tests,
        }

    def _build_action_plan(
        self,
        weakest_skill: str,
        skill_scores: Dict[str, float],
        signals: Dict[str, Any],
        daily_minutes: int,
    ) -> List[Dict[str, Any]]:
        actions: List[Dict[str, Any]] = []
        skill_label = {
            "reading": "Reading",
            "listening": "Listening",
            "writing": "Writing",
            "speaking": "Speaking",
        }.get(weakest_skill, "tổng hợp")

        # 1. Suggested test for weakest skill or onboarding diagnostic
        suggested_tests = signals.get("suggested_tests", [])
        if not skill_scores:
            actions.append({
                "id": "diagnostic-cat",
                "category": "assessment",
                "title": "Làm bài Đánh giá năng lực thích ứng (CAT)",
                "reason": "Chưa có đủ dữ liệu điểm thi IELTS để xác định kỹ năng yếu nhất.",
                "duration_minutes": 10,
                "action_url": "/student/adaptive-quiz",
                "badge": "Bước 1",
            })
        elif suggested_tests:
            top_test = suggested_tests[0]
            actions.append({
                "id": f"test-{top_test['id']}",
                "category": "exam",
                "title": f"Luyện đề: {top_test['title']}",
                "reason": f"Kỹ năng {skill_label} hiện đang là điểm ưu tiên cần cải thiện nhất.",
                "duration_minutes": min(int(top_test.get("time_limit_minutes") or 30), max(20, daily_minutes)),
                "action_url": "/student/tests",
                "badge": skill_label,
            })

        # 2. Unresolved mistakes
        mistakes_info = signals.get("mistakes", {})
        if mistakes_info.get("unresolved_count", 0) > 0:
            cnt = mistakes_info["unresolved_count"]
            top_sk = mistakes_info.get("top_skill") or "nhiều kỹ năng"
            actions.append({
                "id": "review-mistakes",
                "category": "mistakes",
                "title": f"Ôn lại {min(cnt, 10)} lỗi sai chưa khắc phục",
                "reason": f"Bạn đang có {cnt} câu sai trong sổ tay (tập trung ở {top_sk}).",
                "duration_minutes": 10,
                "action_url": "/student/mistakes",
                "badge": "Sổ tay lỗi sai",
            })

        # 3. Flashcards due today
        fc_info = signals.get("flashcards", {})
        due = fc_info.get("due_today", 0)
        if due > 0:
            actions.append({
                "id": "flashcards-due",
                "category": "vocabulary",
                "title": f"Ôn {min(due, 20)} thẻ Flashcard đến hạn",
                "reason": f"Thuật toán FSRS phát hiện {due} thẻ cần ôn ngay để tránh quên.",
                "duration_minutes": 10,
                "action_url": "/student/flashcards",
                "badge": "Từ vựng FSRS",
            })
        elif fc_info.get("suggested_decks"):
            deck = fc_info["suggested_decks"][0]
            actions.append({
                "id": f"deck-{deck['id']}",
                "category": "vocabulary",
                "title": f"Học từ vựng: {deck['title']}",
                "reason": "Duy trì thói quen mở rộng vốn từ mỗi ngày.",
                "duration_minutes": 10,
                "action_url": f"/student/flashcards/{deck['id']}",
                "badge": "Từ vựng",
            })

        # 4. Pronunciation weak phonemes
        pron_info = signals.get("pronunciation", {})
        weak_ph = pron_info.get("weak_phonemes", [])
        if weak_ph:
            ph_list = ", ".join(f"/{p['phoneme']}/" for p in weak_ph[:2])
            actions.append({
                "id": "pronunciation-weak",
                "category": "pronunciation",
                "title": f"Luyện phát âm âm vị yếu ({ph_list})",
                "reason": "Điểm trung bình 7 ngày gần nhất của các âm vị này còn thấp.",
                "duration_minutes": 8,
                "action_url": "/student/pronunciation",
                "badge": "Phát âm IPA",
            })
        elif weakest_skill == "speaking":
            actions.append({
                "id": "pronunciation-daily",
                "category": "pronunciation",
                "title": "Thực hành phát âm 5 câu chuẩn IELTS",
                "reason": "Cải thiện độ rõ ràng và ngữ điệu cho kỹ năng Speaking.",
                "duration_minutes": 8,
                "action_url": "/student/pronunciation",
                "badge": "Speaking",
            })

        return actions[:4]

    def _build_roadmap_phases(
        self,
        current_band: Optional[float],
        target_band: float,
        estimated_weeks: int,
        weakest_skill: str,
        daily_minutes: int,
    ) -> List[Dict[str, Any]]:
        start = current_band if current_band and current_band > 0 else max(4.0, target_band - 1.5)
        gap = max(0.5, target_band - start)
        total_weeks = max(4, estimated_weeks or int(round(gap * 6)))
        num_phases = 3 if total_weeks >= 8 else 2
        weeks_per_phase = max(2, round(total_weeks / num_phases))

        focus_map = {
            "reading": ["Skimming & Scanning", "Matching Headings & T/F/NG", "Luyện tốc độ 60 phút"],
            "listening": ["Nghe bắt từ khóa & Section 1-2", "Multiple Choice & Map Labeling", "Full Test áp lực thời gian"],
            "writing": ["Cấu trúc Task 1 & Task 2", "Phát triển lập luận & từ vựng C1", "Chấm sửa chi tiết theo rubric"],
            "speaking": ["Phát âm IPA & trôi chảy Part 1", "Mở rộng ý tưởng Part 2", "Lập luận nâng cao Part 3"],
        }
        focus_steps = focus_map.get(weakest_skill, ["Củng cố nền tảng 4 kỹ năng", "Luyện dạng bài trọng tâm", "Tổng duyệt Mock Exam"])

        phases: List[Dict[str, Any]] = []
        week_cursor = 1
        for i in range(num_phases):
            phase_target = round(min(9.0, start + gap * ((i + 1) / num_phases)) * 2) / 2
            end_week = min(total_weeks, week_cursor + weeks_per_phase - 1) if i < num_phases - 1 else total_weeks
            phase_focus = focus_steps[min(i, len(focus_steps) - 1)]
            status = "in_progress" if i == 0 else "upcoming"
            phases.append({
                "phase_number": i + 1,
                "title": f"Giai đoạn {i + 1}: {phase_focus}",
                "weeks_range": f"Tuần {week_cursor}–{end_week}",
                "target_band": phase_target,
                "target_cefr": self._band_to_cefr(phase_target),
                "status": status,
                "focus_skill": weakest_skill if weakest_skill != "unknown" else "general",
                "weekly_tasks": [
                    f"Duy trì {daily_minutes} phút tự học mỗi ngày để giữ chuỗi streak.",
                    f"Hoàn thành 2 bài luyện tập trọng tâm: {phase_focus}.",
                    "Ôn lại toàn bộ lỗi sai phát sinh trong sổ tay và thẻ Flashcard đến hạn.",
                ],
            })
            week_cursor = end_week + 1
        return phases

    def get_score_history(self, db: Session, student_id: UUID) -> List[Dict[str, Any]]:
        """
        Lấy lịch sử điểm (tất cả attempts đã có điểm, per skill): [{date, skill, score}]
        """
        entries = self._compute_attempt_skill_scores(db, student_id)
        entries_with_date = [e for e in entries if e["submitted_at"] is not None]
        entries_with_date.sort(key=lambda e: e["submitted_at"])
        return [
            {
                "date": e["submitted_at"].isoformat(),
                "skill": e["skill"],
                "score": float(e["score"]),
            }
            for e in entries_with_date
        ]

    def get_recent_ai_feedback(self, db: Session, student_id: UUID, limit: int = 5) -> List[str]:
        """
        Query recent AI feedback from graded or submitted (AI-scored) test responses.
        Returns list of feedback strings for LLM context.
        """
        feedbacks = db.query(TestResponse.ai_feedback)\
            .join(TestAttempt, TestAttempt.id == TestResponse.attempt_id)\
            .filter(
                TestAttempt.student_id == student_id,
                TestAttempt.status.in_([AttemptStatus.GRADED, AttemptStatus.SUBMITTED]),
                TestAttempt.deleted_at.is_(None),
                TestResponse.ai_feedback != None,
                TestResponse.ai_feedback != ''
            )\
            .order_by(desc(TestAttempt.submitted_at))\
            .limit(limit)\
            .all()
        
        return [f[0] for f in feedbacks if f[0]]

    def get_suggested_test_ids(self, db: Session, student_id: UUID, weakest_skill: str, difficulty: str = "medium") -> List[str]:
        """
        Query tests matching the student's weakest skill and difficulty level.
        Excludes tests already attempted by the student.
        Returns list of test ID strings.
        """
        # Map skill string to SkillArea enum
        skill_map = {
            "reading": SkillArea.READING,
            "listening": SkillArea.LISTENING,
            "writing": SkillArea.WRITING,
            "speaking": SkillArea.SPEAKING
        }
        skill_enum = skill_map.get(weakest_skill)
        if not skill_enum:
            return []
        
        # Map difficulty string to DifficultyLevel enum
        diff_map = {
            "easy": [DifficultyLevel.VERY_EASY, DifficultyLevel.EASY],
            "medium": [DifficultyLevel.EASY, DifficultyLevel.MEDIUM],
            "hard": [DifficultyLevel.MEDIUM, DifficultyLevel.HARD, DifficultyLevel.VERY_HARD]
        }
        diff_levels = diff_map.get(difficulty, [DifficultyLevel.MEDIUM])
        
        # Get test IDs that the student has already attempted
        attempted_test_ids = db.query(TestAttempt.test_id)\
            .filter(TestAttempt.student_id == student_id)\
            .subquery()
        
        # Find tests that contain questions with the matching skill_area
        # and haven't been attempted by this student
        from sqlalchemy.orm import aliased
        from app.models.test import TestSection
        
        test_ids = db.query(Test.id)\
            .join(TestSection, TestSection.test_id == Test.id)\
            .filter(
                TestSection.skill_area == skill_enum,
                Test.status.in_(['published', 'active']),
                ~Test.id.in_(attempted_test_ids)
            )\
            .distinct()\
            .limit(5)\
            .all()
        
        return [str(t[0]) for t in test_ids]

    async def get_rag_materials(self, weakest_skill: str) -> List[Dict[str, Any]]:
        """
        Call Chatbot service to search for materials related to the weakest skill.
        """
        chatbot_url = f"{settings.CHATBOT_SERVICE_URL}/search"
        headers = {"x-api-key": settings.CHATBOT_API_KEY}
        
        query_map = {
            "reading": "tài liệu luyện đọc reading IELTS",
            "listening": "tài liệu luyện nghe listening IELTS",
            "writing": "tài liệu luyện viết writing IELTS",
            "speaking": "tài liệu luyện nói speaking IELTS"
        }
        query = query_map.get(weakest_skill, "tài liệu luyện thi IELTS tổng hợp")
        
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(chatbot_url, params={"query": query, "top_k": 3}, headers=headers, timeout=5.0)
                if resp.status_code == 200:
                    data = resp.json()
                    if data.get("status") == "success":
                        materials = []
                        admin_keywords = ["nội quy", "noi quy", "policy", "chính sách", "chinh sach", "rule", "hướng dẫn", "huong dan", "quy định", "quy dinh"]
                        for res in data.get("results", []):
                            filename = res.get("filename", "Tài liệu học tập")
                            filename_lower = filename.lower()
                            if any(kw in filename_lower for kw in admin_keywords):
                                continue
                            materials.append({
                                "title": filename,
                                "source": "RAG Center",
                                "relevance_score": round(1.0 / (1.0 + res.get("distance", 1.0)), 2)
                            })
                        return materials
        except Exception as e:
            logger.error(f"Failed to fetch RAG materials: {e}")
            
        return []

    def get_suggested_course(self, db: Session, predicted_band: float) -> Optional[Dict[str, Any]]:
        """
        Suggest the next course based on predicted band.
        """
        if predicted_band < 4.5:
            target_levels = [CourseLevel.ELEMENTARY]
        elif predicted_band < 5.5:
            target_levels = [CourseLevel.INTERMEDIATE]
        elif predicted_band < 6.5:
            target_levels = [CourseLevel.UPPER_INTERMEDIATE]
        else:
            target_levels = [CourseLevel.ADVANCED]

        course = db.query(Course)\
            .filter(Course.status == CourseStatus.ACTIVE, Course.level.in_(target_levels))\
            .first()
            
        if course:
            level_val = course.level.value if hasattr(course.level, 'value') else str(course.level)
            return {
                "id": str(course.id),
                "name": course.name,
                "level": level_val,
                "description": course.description
            }
        return None

    # ─── AI Service Call (Production — No Mock) ───────────────────────

    async def call_ai_service(self, student_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Proxy call to tungtung-recommendation AI service with fast bounded timeout
        (connect=3s, read=12s) and Redis-backed 60s circuit breaker.
        """
        if await recommendation_cb.is_open():
            record_ai_call("recommendation", "recommend", "circuit_open", 0.0)
            raise APIException(
                status_code=503,
                code="AI_CIRCUIT_OPEN",
                message="AI service đang tạm ngắt mạch bảo vệ (60s), dùng bộ tổng hợp cục bộ.",
            )

        service_url = getattr(settings, 'RECOMMENDATION_SERVICE_URL', None)
        if not service_url:
            raise APIException(
                status_code=503,
                code="AI_SERVICE_NOT_CONFIGURED",
                message="RECOMMENDATION_SERVICE_URL chưa được cấu hình. Vui lòng liên hệ admin."
            )

        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=build_httpx_timeout()) as client:
                resp = await client.post(
                    f"{service_url.rstrip('/')}/recommend",
                    json=student_data,
                )
                resp.raise_for_status()
                await recommendation_cb.record_success()
                record_ai_call("recommendation", "recommend", "success", (time.perf_counter() - started) * 1000.0)
                return resp.json()
        except httpx.TimeoutException:
            await recommendation_cb.record_failure(trip_immediately=True)
            record_ai_call("recommendation", "recommend", "timeout", (time.perf_counter() - started) * 1000.0)
            raise APIException(
                status_code=504,
                code="AI_SERVICE_TIMEOUT",
                message="AI service phản hồi chậm (quá ngưỡng 12s). Đã chuyển sang bộ tổng hợp cục bộ.",
            )
        except httpx.HTTPStatusError as e:
            logger.error(f"AI service error: {e.response.status_code} — {e.response.text}")
            if e.response.status_code >= 500:
                await recommendation_cb.record_failure(trip_immediately=False)
            record_ai_call("recommendation", "recommend", "error", (time.perf_counter() - started) * 1000.0)
            raise APIException(
                status_code=502,
                code="AI_SERVICE_ERROR",
                message=f"AI service trả về lỗi: {e.response.status_code}",
            )
        except httpx.ConnectError:
            await recommendation_cb.record_failure(trip_immediately=True)
            record_ai_call("recommendation", "recommend", "error", (time.perf_counter() - started) * 1000.0)
            raise APIException(
                status_code=503,
                code="AI_SERVICE_UNREACHABLE",
                message="Không thể kết nối tới AI service. Đã chuyển sang bộ tổng hợp cục bộ.",
            )
        except httpx.RequestError as e:
            await recommendation_cb.record_failure(trip_immediately=False)
            record_ai_call("recommendation", "recommend", "error", (time.perf_counter() - started) * 1000.0)
            raise APIException(
                status_code=503,
                code="AI_SERVICE_REQUEST_ERROR",
                message=f"Lỗi mạng khi gọi AI service: {type(e).__name__}",
            )

    # ─── Core Logic ───────────────────────────────────────────────────

    async def generate_recommendation(self, db: Session, student_id: UUID) -> RecommendationLog:
        """Generate a recommendation for a single student using the real AI service."""
        # 1. Aggregate student data from DB
        skill_scores = self.get_student_skill_scores(db, student_id)
        enrollment = self.get_student_enrollment_data(db, student_id)
        target = self.get_student_target(db, student_id)
        days_enrolled = enrollment.get("days_enrolled", 0)
        attendance_rate = enrollment.get("attendance_rate", 0.0)
        
        # 1b. Query AI feedback from past tests
        recent_ai_feedback = self.get_recent_ai_feedback(db, student_id)
        
        # 1c. Pre-detect weakest skill for test suggestion (simple heuristic)
        weakest_skill = min(skill_scores, key=skill_scores.get) if skill_scores else "unknown"
        difficulty = "easy"
        if skill_scores:
            weakest_score = skill_scores.get(weakest_skill, 0)
            if weakest_score >= 6.0:
                difficulty = "hard"
            elif weakest_score >= 4.0:
                difficulty = "medium"
        
        target_band_val = float(target.get("target_band") or 6.5)
        daily_minutes = int(target.get("daily_study_minutes") or 45)
        signals = self.get_student_learning_signals(db, student_id, weakest_skill=weakest_skill)

        # Fallback / enrich canonical skill scores from Adaptive Quiz / Placement Test
        aq_signal = signals.get("adaptive_quiz") or {}
        aq_breakdown = self._extract_canonical_breakdown_scores(aq_signal.get("skill_breakdown"))
        if not skill_scores:
            if aq_breakdown:
                skill_scores = dict(aq_breakdown)
            elif aq_signal.get("estimated_band"):
                aq_skill = str(aq_signal.get("skill_area") or "reading").lower()
                skill_scores = {aq_skill: float(aq_signal["estimated_band"])}
        elif aq_breakdown:
            for sk, band_val in aq_breakdown.items():
                if sk not in skill_scores:
                    skill_scores[sk] = band_val

        # Recompute weakest_skill & difficulty after adaptive-quiz fallback/enrichment
        canonical_scores = {
            sk: float(v)
            for sk, v in skill_scores.items()
            if sk in self.CANONICAL_SKILLS and isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > 0
        }
        if canonical_scores:
            weakest_skill = min(canonical_scores, key=canonical_scores.get)
            weakest_score = canonical_scores[weakest_skill]
        elif skill_scores:
            mistake_top = (signals.get("mistakes") or {}).get("top_skill")
            if mistake_top in self.CANONICAL_SKILLS:
                weakest_skill = mistake_top
            else:
                non_mixed = {
                    sk: float(v)
                    for sk, v in skill_scores.items()
                    if sk != "mixed" and isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > 0
                }
                weakest_skill = min(non_mixed, key=non_mixed.get) if non_mixed else "reading"
            positive_all = [
                float(v)
                for v in skill_scores.values()
                if isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > 0
            ]
            weakest_score = min(positive_all) if positive_all else 0.0
        else:
            weakest_skill = "unknown"
            weakest_score = 0.0

        if weakest_score >= 6.0:
            difficulty = "hard"
        elif weakest_score >= 4.0:
            difficulty = "medium"
        else:
            difficulty = "easy"

        suggested_test_ids = self.get_suggested_test_ids(db, student_id, weakest_skill, difficulty)

        student_data = {
            "student_id": str(student_id),
            "skill_scores": skill_scores,
            "score_history": self.get_score_history(db, student_id),
            "attendance_rate": attendance_rate,
            "days_enrolled": days_enrolled,
            "target_band": target.get("target_band"),
            "target_cefr": target.get("target_cefr"),
            "expected_exam_date": target.get("expected_exam_date"),
            "exam_type": "ielts",
            "days_since_last_activity": self.get_days_since_last_activity(db, student_id),
            "recent_ai_feedback": recent_ai_feedback,
            "suggested_test_ids": suggested_test_ids,
            "learning_signals": {
                **signals,
                "attendance": {"attendance_rate": attendance_rate},
            },
        }

        # 2. Call AI service (with graceful real-data fallback if unreachable/unconfigured)
        try:
            ai_resp = await self.call_ai_service(student_data)
        except APIException as exc:
            logger.warning("Falling back to local DB recommendation builder: %s", exc.message)
            current_avg = round(sum(skill_scores.values()) / len(skill_scores), 1) if skill_scores else None
            gap_weeks = max(4, int(round(max(0.5, target_band_val - (current_avg or 5.0)) * 6))) if current_avg else 0
            ai_resp = {
                "predicted_band": current_avg,
                "predicted_cefr": self._band_to_cefr(current_avg),
                "weakest_skill": weakest_skill,
                "estimated_weeks": gap_weeks,
                "recommendation_type": "daily_practice" if current_avg else "onboarding",
                "recommendation_data": {
                    "title": f"Lộ trình cá nhân hóa hướng tới Band {target_band_val}",
                    "skill": weakest_skill,
                    "difficulty": difficulty,
                    "suggested_test_ids": suggested_test_ids,
                    "tips": {
                        "reading": ["Đọc lướt câu hỏi trước khi quét ý chính trong đoạn văn."],
                        "listening": ["Gạch chân từ khóa và dự đoán loại từ trước khi nghe."],
                        "writing": ["Lập dàn ý rõ ràng 4 đoạn và kiểm soát thời gian Task 1/Task 2."],
                        "speaking": ["Trả lời trực diện, mở rộng lý do và ví dụ ngắn gọn."],
                    },
                },
                "learning_path": {
                    "estimated_weeks": gap_weeks,
                    "milestones": [],
                    "narrative": "Lộ trình được tổng hợp trực tiếp từ dữ liệu học tập hiện tại của bạn.",
                },
            }
        
        # 3. Enhance recommendation with RAG Materials and Course Suggestion
        ai_weak = ai_resp.get("weakest_skill")
        if ai_weak in (None, "", "unknown", "mixed") and weakest_skill in self.CANONICAL_SKILLS:
            weak_skill = weakest_skill
        else:
            weak_skill = ai_weak or weakest_skill
        materials = await self.get_rag_materials(weak_skill)

        positive_skill_vals = [
            float(v)
            for v in skill_scores.values()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > 0
        ]
        current_skill_avg = (
            sum(positive_skill_vals) / len(positive_skill_vals)
            if positive_skill_vals
            else None
        )

        pred_band = ai_resp.get("predicted_band")
        if pred_band is None or pred_band == 0.0:
            # Query student's average IELTS band score (never raw total_score points)
            attempts_query = db.query(TestAttempt.band_score).filter(
                TestAttempt.student_id == student_id,
                TestAttempt.status == AttemptStatus.GRADED,
                TestAttempt.deleted_at.is_(None),
            ).all()
            valid_scores = [
                float(a[0])
                for a in attempts_query
                if a[0] is not None and (isinstance(a[0], (int, float)) or hasattr(a[0], "__float__"))
            ]
            if valid_scores:
                pred_band = self._round_to_half(sum(valid_scores) / len(valid_scores))
            elif current_skill_avg is not None:
                pred_band = self._round_to_half(current_skill_avg)
            elif aq_signal.get("estimated_band"):
                pred_band = self._round_to_half(float(aq_signal["estimated_band"]))
            else:
                pred_band = None

        # Defense-in-depth sanity floor against stale/mis-imputed ML predictions
        pred_cefr = ai_resp.get("predicted_cefr")
        if current_skill_avg is not None and pred_band is not None:
            min_plausible = self._round_to_half(max(0.0, current_skill_avg - 0.5))
            if float(pred_band) < min_plausible:
                logger.warning(
                    "Clamping implausible AI predicted_band %.1f to %.1f for student %s (skill_scores=%s)",
                    float(pred_band),
                    self._round_to_half(current_skill_avg),
                    student_id,
                    skill_scores,
                )
                pred_band = self._round_to_half(current_skill_avg)
                pred_cefr = self._band_to_cefr(pred_band)

        if (pred_cefr is None or pred_cefr == "N/A" or pred_cefr == "") and pred_band is not None:
            pred_cefr = self._band_to_cefr(float(pred_band))

        suggested_course = None
        if pred_band is not None:
            suggested_course = self.get_suggested_course(db, float(pred_band))
        
        if "recommendation_data" not in ai_resp:
            ai_resp["recommendation_data"] = {}
            
        ai_resp["recommendation_data"]["materials"] = materials
        ai_resp["recommendation_data"]["suggested_tests"] = signals.get("suggested_tests", [])
        ai_resp["recommendation_data"]["signals"] = signals
        ai_resp["recommendation_data"]["action_plan"] = self._build_action_plan(
            weakest_skill=weak_skill,
            skill_scores=skill_scores,
            signals=signals,
            daily_minutes=daily_minutes,
        )
        if suggested_course:
            ai_resp["recommendation_data"]["suggested_course"] = suggested_course

        est_weeks_val = int(ai_resp.get("estimated_weeks") or 0)
        if not isinstance(ai_resp.get("learning_path"), dict):
            ai_resp["learning_path"] = {"estimated_weeks": est_weeks_val, "milestones": [], "narrative": ""}
        ai_resp["learning_path"]["phases"] = self._build_roadmap_phases(
            current_band=float(pred_band) if pred_band is not None else None,
            target_band=target_band_val,
            estimated_weeks=est_weeks_val,
            weakest_skill=weak_skill,
            daily_minutes=daily_minutes,
        )
        if not ai_resp["learning_path"].get("milestones"):
            ai_resp["learning_path"]["milestones"] = [
                {
                    "month": idx + 1,
                    "target_band": ph["target_band"],
                    "target_cefr": ph["target_cefr"],
                    "focus": ph["title"],
                }
                for idx, ph in enumerate(ai_resp["learning_path"]["phases"])
            ]
        
        # 4. Save log to DB
        log = RecommendationLog(
            student_id=student_id,
            skill_scores=skill_scores,
            attendance_rate=attendance_rate,
            target_band=target.get("target_band"),
            target_cefr=target.get("target_cefr"),
            predicted_band=pred_band,
            predicted_cefr=pred_cefr,
            weakest_skill=weak_skill,
            estimated_weeks=ai_resp.get("estimated_weeks"),
            recommendation_type=ai_resp.get("recommendation_type"),
            recommendation_data=ai_resp.get("recommendation_data"),
            learning_path=ai_resp.get("learning_path")
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        return log

    async def update_student_goal_and_refresh(
        self,
        db: Session,
        student_id: UUID,
        target_band: Optional[float] = None,
        expected_exam_date: Optional[str] = None,
        daily_study_minutes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Cập nhật mục tiêu học tập của học viên, xóa cache và sinh lại lộ trình ngay."""
        user = db.query(User).filter(User.id == student_id).first()
        if not user:
            raise APIException(status_code=404, code="USER_NOT_FOUND", message="Không tìm thấy người dùng.")

        prefs = dict(user.preferences or {})
        if target_band is not None:
            prefs["target_band"] = max(4.0, min(9.0, float(target_band)))
            prefs["target_cefr"] = self._band_to_cefr(prefs["target_band"])
        if expected_exam_date is not None:
            prefs["expected_exam_date"] = expected_exam_date.strip() or None
        if daily_study_minutes is not None:
            prefs["daily_study_minutes"] = max(15, min(240, int(daily_study_minutes)))

        user.preferences = prefs
        db.commit()

        await self.invalidate_student_recommendation_cache(db, student_id)
        log = await self.generate_recommendation(db, student_id)
        return self._serialize_log(log)

    async def generate_batch(self, db: Session, student_ids: List[UUID]) -> Dict[str, int]:
        """
        Generate recommendations for multiple students in parallel.
        Uses asyncio.gather with semaphore to limit concurrent AI calls.
        """
        semaphore = asyncio.Semaphore(5)  # Max 5 concurrent AI calls
        generated = 0
        errors = 0
        error_details = []

        async def _generate_one(sid: UUID):
            nonlocal generated, errors
            async with semaphore:
                try:
                    await self.generate_recommendation(db, sid)
                    generated += 1
                except Exception as e:
                    errors += 1
                    error_details.append({"student_id": str(sid), "error": str(e)})
                    logger.error(f"Batch recommendation error for {sid}: {e}")

        await asyncio.gather(*[_generate_one(sid) for sid in student_ids])

        return {
            "generated": generated,
            "errors": errors,
            "total": len(student_ids),
            "error_details": error_details[:10]  # Cap at 10 for response size
        }

    async def invalidate_student_recommendation_cache(
        self,
        db: Session,
        student_id: Optional[UUID],
    ) -> None:
        """Invalidate today's Redis recommendation cache and DB log for a student."""
        if not student_id:
            return
        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        cache_key = f"rec:{student_id}:{today}"

        if redis_manager.redis_client:
            try:
                await redis_manager.redis_client.delete(cache_key)
            except Exception as e:
                logger.warning(f"Redis delete error for {cache_key}: {e}")

        try:
            start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
            stale_logs = db.query(RecommendationLog).filter(
                RecommendationLog.student_id == student_id,
                RecommendationLog.generated_at >= start_of_day,
                RecommendationLog.deleted_at.is_(None),
            ).all()
            for row in stale_logs:
                row.deleted_at = now
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning(f"Failed to soft-delete today's recommendation log for {student_id}: {e}")

    def invalidate_student_recommendation_cache_sync(
        self,
        db: Session,
        student_id: Optional[UUID],
    ) -> None:
        """Synchronous cache invalidation helper for sync endpoints/services."""
        if not student_id:
            return
        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        cache_key = f"rec:{student_id}:{today}"

        if redis_manager.redis_client:
            try:
                import anyio
                anyio.from_thread.run(redis_manager.redis_client.delete, cache_key)
            except Exception as e:
                logger.warning(f"Redis sync delete error for {cache_key}: {e}")

        try:
            start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
            stale_logs = db.query(RecommendationLog).filter(
                RecommendationLog.student_id == student_id,
                RecommendationLog.generated_at >= start_of_day,
                RecommendationLog.deleted_at.is_(None),
            ).all()
            for row in stale_logs:
                row.deleted_at = now
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning(f"Failed to soft-delete today's recommendation log for {student_id}: {e}")

    @staticmethod
    def _serialize_log(log: RecommendationLog) -> Dict[str, Any]:
        return {
            "id": str(log.id),
            "student_id": str(log.student_id),
            "generated_at": log.generated_at.isoformat() if log.generated_at else None,
            "is_read": log.is_read,
            "skill_scores": log.skill_scores,
            "attendance_rate": float(log.attendance_rate) if log.attendance_rate is not None else None,
            "target_band": float(log.target_band) if log.target_band is not None else None,
            "target_cefr": log.target_cefr,
            "predicted_band": float(log.predicted_band) if log.predicted_band is not None else None,
            "predicted_cefr": log.predicted_cefr,
            "weakest_skill": log.weakest_skill,
            "estimated_weeks": log.estimated_weeks,
            "recommendation_type": log.recommendation_type,
            "recommendation_data": log.recommendation_data,
            "learning_path": log.learning_path,
        }

    async def get_today(self, db: Session, student_id: UUID) -> dict:
        """Get today's recommendation. Check cache → DB → generate new (with self-healing)."""
        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        cache_key = f"rec:{student_id}:{today}"

        # 1. Check Redis cache (unwrap legacy raw dict or {"data": ...})
        if redis_manager.redis_client:
            try:
                cached = await redis_manager.redis_client.get(cache_key)
                if cached:
                    parsed = json.loads(cached)
                    payload = (
                        parsed["data"]
                        if (isinstance(parsed, dict) and isinstance(parsed.get("data"), dict))
                        else parsed
                    )
                    if isinstance(payload, dict) and payload:
                        should_heal = self._is_anomalous_band_payload(payload) or (
                            self._is_empty_onboarding_payload(payload)
                            and self._has_student_band_data(db, student_id)
                        )
                        if should_heal:
                            await self.invalidate_student_recommendation_cache(db, student_id)
                        else:
                            return {"data": payload}
            except Exception as e:
                logger.warning(f"Redis get error: {e}")

        # 2. Check DB for today's recommendation
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        log = db.query(RecommendationLog).filter(
            RecommendationLog.student_id == student_id,
            RecommendationLog.generated_at >= start_of_day,
            RecommendationLog.deleted_at.is_(None),
        ).order_by(desc(RecommendationLog.generated_at)).first()

        # Self-heal stale onboarding or anomalous predicted_band log
        if log:
            serialized = self._serialize_log(log)
            should_heal_log = self._is_anomalous_band_payload(serialized) or (
                self._is_empty_onboarding_payload(serialized)
                and self._has_student_band_data(db, student_id)
            )
            if should_heal_log:
                await self.invalidate_student_recommendation_cache(db, student_id)
                log = None

        if not log:
            # 3. Generate new recommendation from AI service, fallback to latest or baseline
            try:
                log = await self.generate_recommendation(db, student_id)
            except Exception as e:
                logger.warning(f"Could not generate AI recommendation for student {student_id}: {e}. Falling back to latest log.")
                log = db.query(RecommendationLog).filter(
                    RecommendationLog.student_id == student_id,
                    RecommendationLog.deleted_at.is_(None),
                ).order_by(desc(RecommendationLog.generated_at)).first()

        if not log:
            # Baseline fallback if student has never generated any recommendation yet
            target = self.get_student_target(db, student_id)
            skill_scores = self.get_student_skill_scores(db, student_id)
            result = {
                "id": None,
                "student_id": str(student_id),
                "generated_at": now.isoformat(),
                "is_read": False,
                "skill_scores": skill_scores,
                "attendance_rate": 100.0,
                "target_band": target.get("target_band", 6.5),
                "target_cefr": target.get("target_cefr", "B2"),
                "predicted_band": 5.0,
                "predicted_cefr": "B1",
                "weakest_skill": "reading",
                "estimated_weeks": 8,
                "recommendation_type": "daily_focus",
                "recommendation_data": {
                    "title": "Kế hoạch rèn luyện hôm nay",
                    "skill": "reading",
                    "difficulty": "medium",
                    "suggested_test_ids": [],
                    "tips": ["Luyện đọc hiểu 20 phút mỗi ngày", "Tra cứu và ghi chú từ mới theo chủ đề"],
                    "materials": []
                },
                "learning_path": {
                    "estimated_weeks": 8,
                    "milestones": [
                        {"month": 1, "target_band": 5.5, "target_cefr": "B2", "focus": "Củng cố từ vựng và ngữ pháp nền tảng"}
                    ],
                    "narrative": "Tập trung cải thiện các kỹ năng nền tảng và duy trì việc làm bài tập đều đặn."
                }
            }
            return {"data": result}

        result = self._serialize_log(log)

        # 4. Cache to Redis (TTL 24h)
        if redis_manager.redis_client:
            try:
                await redis_manager.redis_client.setex(cache_key, 86400, json.dumps(result))
            except Exception as e:
                logger.warning(f"Redis set error: {e}")

        return {"data": result}


recommendation_service = RecommendationService()
