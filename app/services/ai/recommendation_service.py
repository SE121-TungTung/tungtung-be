import json
import httpx
import asyncio
import logging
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

logger = logging.getLogger(__name__)


class RecommendationService:
    """
    Production recommendation service — no mock fallback.
    Calls tungtung-recommendation AI service for real ML inference + LLM generation.
    """

    # ─── Data Aggregation Queries ─────────────────────────────────────

    @staticmethod
    def _round_to_half(score: float) -> float:
        clamped = max(0.0, min(9.0, float(score)))
        return round(clamped * 2) / 2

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
            "expected_exam_date": prefs.get("expected_exam_date")
        }

    def get_days_since_last_activity(self, db: Session, student_id: UUID) -> int:
        """
        Tính số ngày kể từ lần cuối student có hoạt động: test hoặc attendance
        """
        last_test = db.query(func.max(TestAttempt.submitted_at))\
            .filter(TestAttempt.student_id == student_id)\
            .scalar()

        # get last session attendance
        from app.models.session_attendance import AttendanceRecord
        last_attendance = db.query(func.max(AttendanceRecord.check_in_time))\
            .filter(AttendanceRecord.student_id == student_id)\
            .scalar()
            
        times = []
        if last_test:
            times.append(last_test)
        if last_attendance:
            times.append(last_attendance)
            
        if not times:
            return -1  # never active
            
        last_activity = max(times)
        now = datetime.now(last_activity.tzinfo) if last_activity.tzinfo else datetime.now(timezone.utc)
        return (now - last_activity).days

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
        Proxy call to tungtung-recommendation AI service.
        No mock fallback — RECOMMENDATION_SERVICE_URL must be configured.
        """
        service_url = getattr(settings, 'RECOMMENDATION_SERVICE_URL', None)
        if not service_url:
            raise APIException(
                status_code=503,
                code="AI_SERVICE_NOT_CONFIGURED",
                message="RECOMMENDATION_SERVICE_URL chưa được cấu hình. Vui lòng liên hệ admin."
            )

        # Retry logic: 2 retries with exponential backoff for HF Spaces cold start
        max_retries = 2
        for attempt in range(max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=90) as client:
                    resp = await client.post(
                        f"{service_url}/recommend",
                        json=student_data
                    )
                    resp.raise_for_status()
                    return resp.json()
            except httpx.TimeoutException:
                if attempt < max_retries:
                    wait_time = 2 ** attempt * 5  # 5s, 10s
                    logger.warning(f"AI service timeout (attempt {attempt + 1}), retrying in {wait_time}s...")
                    await asyncio.sleep(wait_time)
                else:
                    raise APIException(
                        status_code=504,
                        code="AI_SERVICE_TIMEOUT",
                        message="AI service không phản hồi sau nhiều lần thử. Có thể đang cold start."
                    )
            except httpx.HTTPStatusError as e:
                logger.error(f"AI service error: {e.response.status_code} — {e.response.text}")
                raise APIException(
                    status_code=502,
                    code="AI_SERVICE_ERROR",
                    message=f"AI service trả về lỗi: {e.response.status_code}"
                )
            except httpx.ConnectError:
                raise APIException(
                    status_code=503,
                    code="AI_SERVICE_UNREACHABLE",
                    message="Không thể kết nối tới AI service. Kiểm tra URL và trạng thái HF Space."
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
            "suggested_test_ids": suggested_test_ids
        }
        
        # 2. Call real AI service (no mock)
        ai_resp = await self.call_ai_service(student_data)
        
        # 3. Enhance recommendation with RAG Materials and Course Suggestion
        weak_skill = ai_resp.get("weakest_skill", weakest_skill)
        materials = await self.get_rag_materials(weak_skill)
        
        pred_band = ai_resp.get("predicted_band")
        if pred_band is None or pred_band == 0.0:
            # Query student's average test score
            attempts_query = db.query(TestAttempt.total_score).filter(
                TestAttempt.student_id == student_id,
                TestAttempt.status == AttemptStatus.GRADED
            ).all()
            valid_scores = [a[0] for a in attempts_query if a[0] is not None]
            if valid_scores:
                pred_band = sum(valid_scores) / len(valid_scores)
            else:
                pred_band = None

        pred_cefr = ai_resp.get("predicted_cefr")
        if (pred_cefr is None or pred_cefr == "N/A" or pred_cefr == "") and pred_band is not None:
            # Map band to CEFR
            if pred_band >= 8.5:
                pred_cefr = "C2"
            elif pred_band >= 7.0:
                pred_cefr = "C1"
            elif pred_band >= 5.5:
                pred_cefr = "B2"
            elif pred_band >= 4.0:
                pred_cefr = "B1"
            elif pred_band >= 3.0:
                pred_cefr = "A2"
            else:
                pred_cefr = "A1"

        suggested_course = None
        if pred_band is not None:
            suggested_course = self.get_suggested_course(db, float(pred_band))
        
        if "recommendation_data" not in ai_resp:
            ai_resp["recommendation_data"] = {}
            
        ai_resp["recommendation_data"]["materials"] = materials
        if suggested_course:
            ai_resp["recommendation_data"]["suggested_course"] = suggested_course
        
        # 4. Save log to DB
        log = RecommendationLog(
            student_id=student_id,
            skill_scores=skill_scores,
            attendance_rate=attendance_rate,
            target_band=target.get("target_band"),
            target_cefr=target.get("target_cefr"),
            predicted_band=pred_band,
            predicted_cefr=pred_cefr,
            weakest_skill=ai_resp.get("weakest_skill"),
            estimated_weeks=ai_resp.get("estimated_weeks"),
            recommendation_type=ai_resp.get("recommendation_type"),
            recommendation_data=ai_resp.get("recommendation_data"),
            learning_path=ai_resp.get("learning_path")
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        return log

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
            db.query(RecommendationLog).filter(
                RecommendationLog.student_id == student_id,
                RecommendationLog.generated_at >= start_of_day,
            ).delete()
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning(f"Failed to delete today's recommendation log for {student_id}: {e}")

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
                        if self._is_empty_onboarding_payload(payload) and self.get_student_skill_scores(db, student_id):
                            await self.invalidate_student_recommendation_cache(db, student_id)
                        else:
                            return {"data": payload}
            except Exception as e:
                logger.warning(f"Redis get error: {e}")

        # 2. Check DB for today's recommendation
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        log = db.query(RecommendationLog).filter(
            RecommendationLog.student_id == student_id,
            RecommendationLog.generated_at >= start_of_day
        ).order_by(desc(RecommendationLog.generated_at)).first()

        # Self-heal stale onboarding log if student now has scored test data
        if log and self._is_empty_onboarding_payload(self._serialize_log(log)):
            if self.get_student_skill_scores(db, student_id):
                await self.invalidate_student_recommendation_cache(db, student_id)
                log = None

        if not log:
            # 3. Generate new recommendation from AI service, fallback to latest or baseline
            try:
                log = await self.generate_recommendation(db, student_id)
            except Exception as e:
                logger.warning(f"Could not generate AI recommendation for student {student_id}: {e}. Falling back to latest log.")
                log = db.query(RecommendationLog).filter(
                    RecommendationLog.student_id == student_id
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
