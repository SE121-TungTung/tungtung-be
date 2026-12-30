# app/services/test/test_attempt_service.py

from decimal import Decimal
import math

from sqlalchemy import func, text
from sqlalchemy.orm import Session, joinedload
from fastapi import BackgroundTasks, HTTPException, UploadFile
from uuid import UUID
from datetime import datetime, timezone
from typing import Any, Optional

from app.core.exceptions import APIException
from app.models.user import User, UserRole
from app.models.academic import Class
from app.models.test import (
    Test, TestAttempt, TestQuestion,
    TestResponse, QuestionBank, TestSection,
    QuestionGroup, TestSectionPart,
    AttemptStatus, AIGradingStatus, QuestionType, TestStatus
)
from app.schemas.base_schema import PaginationMetadata, PaginationResponse
from app.services.test.ai_grade import ai_grade_service
from app.schemas.test.test_attempt import (
    StartAttemptResponse,
    SubmitAttemptRequest,
    SubmitAttemptResponse,
    GuestSubmitAttemptResponse,
    QuestionResult,
    GradeAttemptRequest,
    TestAttemptSummaryResponse,
    TestAttemptHistoryResponse,
    AttemptGradingStatusResponse,
)
from app.schemas.test.test_read import (
    TestAttemptDetailResponse,
    QuestionResultResponse,
    ParaphrasePairSchema,
    DetailedQuestionExplanationResponse,
)

from app.services.infra.gemini_client import call_gemini_json

from app.services.system.audit_log_service import audit_service
from app.models.audit_log import AuditAction

from app.services.system.notification_service import notification_service
from app.schemas.system.notification import NotificationCreate
from app.models.notification import NotificationType, NotificationPriority
from app.services.test.test_grader_service import (
    compute_writing_band,
    get_grader,
    normalize_rubric_scores,
    raw_score_to_ielts_band,
    round_ielts_band,
)
from app.services.ai.recommendation_service import recommendation_service
from app.core.redis import redis_manager
from app.core.rate_limit import ai_grader_user_limiter, guest_ai_grader_ip_limiter

class AttemptService:
    
    # ============================================================
    # 1. START ATTEMPT
    # ============================================================
    def start_attempt(
        self,
        db: Session,
        test_id: UUID,
        student_id: UUID,
        user_role: Optional[UserRole] = None,
    ) -> StartAttemptResponse:
        # Load test
        test: Test = db.query(Test).filter(Test.id == test_id, Test.deleted_at.is_(None)).first()
        if not test:
            raise HTTPException(status_code=404, detail="Test not found")

        # Enforce published status & class enrollment for non-staff callers
        from app.models.test import TestVisibility
        from app.repositories.test_repository import STAFF_ROLES, test_repository

        if test.visibility == TestVisibility.PERSONAL_PRACTICE and test.owner_student_id != student_id:
            raise APIException(
                status_code=403,
                code="FORBIDDEN_PERSONAL_PRACTICE",
                message="Bạn không có quyền bắt đầu bài luyện tập cá nhân của người khác.",
            )

        if user_role is not None and user_role not in STAFF_ROLES:
            if test.status != TestStatus.PUBLISHED:
                raise APIException(
                    status_code=403,
                    code="TEST_NOT_PUBLISHED",
                    message="Bài thi chưa được xuất bản.",
                )
            if test.class_id is not None:
                enrolled_ids = test_repository.get_student_enrolled_class_ids(
                    db, student_id, active_only=True
                )
                if test.class_id not in enrolled_ids:
                    raise APIException(
                        status_code=403,
                        code="FORBIDDEN_CLASS_TEST",
                        message="Bạn chưa ghi danh vào lớp học của bài thi này.",
                    )

        # Check start/end time
        now = datetime.now(timezone.utc)
        if test.start_time and now < test.start_time:
            raise HTTPException(status_code=400, detail="Test not started yet")
        if test.end_time and now > test.end_time:
            raise HTTPException(status_code=400, detail="Test has ended")

        # Prevent concurrent duplicate attempt creation on PostgreSQL
        bind = db.get_bind() if hasattr(db, "get_bind") else getattr(db, "bind", None)
        if bind is not None and getattr(getattr(bind, "dialect", None), "name", None) == "postgresql":
            db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                {"lock_key": f"start_attempt:{test_id}:{student_id}"},
            )

        # 1. Resume existing IN_PROGRESS attempt even if max_attempts == 1
        existing = db.query(TestAttempt).filter(
            TestAttempt.test_id == test_id,
            TestAttempt.student_id == student_id,
            TestAttempt.status == AttemptStatus.IN_PROGRESS,
            TestAttempt.deleted_at.is_(None),
        ).first()

        if existing:
            return StartAttemptResponse(
                attempt_id=existing.id,
                test_id=existing.test_id,
                started_at=existing.started_at,
                attempt_number=existing.attempt_number
            )

        # 2. Check max attempts (exclude cancelled drafts so user can restart after cancelling)
        count = db.query(TestAttempt).filter(
            TestAttempt.test_id == test_id,
            TestAttempt.student_id == student_id,
            TestAttempt.status != AttemptStatus.CANCELLED,
            TestAttempt.deleted_at.is_(None),
        ).count()

        if count >= test.max_attempts:
            raise HTTPException(status_code=400, detail="Max attempts reached")

        raw_max_num = db.query(func.max(TestAttempt.attempt_number)).filter(
            TestAttempt.test_id == test_id,
            TestAttempt.student_id == student_id,
        ).scalar()
        next_attempt_number = (
            raw_max_num
            if isinstance(raw_max_num, int)
            else (0 if raw_max_num is None else count)
        ) + 1

        # 3. Create new attempt
        attempt = TestAttempt(
            test_id=test_id,
            student_id=student_id,
            attempt_number=next_attempt_number,
            status=AttemptStatus.IN_PROGRESS,
            started_at=now
        )
        db.add(attempt)
        db.commit()
        db.refresh(attempt)

        return StartAttemptResponse(
            attempt_id=attempt.id,
            test_id=attempt.test_id,
            started_at=attempt.started_at,
            attempt_number=attempt.attempt_number
        )

    def start_guest_attempt(self, db: Session, test_id: UUID, guest_session_id: str) -> StartAttemptResponse:
        from app.models.test import TestVisibility

        test = (
            db.query(Test)
            .filter(
                Test.id == test_id,
                Test.deleted_at.is_(None),
                Test.status == TestStatus.PUBLISHED,
                Test.class_id.is_(None),
                Test.visibility == TestVisibility.PUBLIC,
            )
            .first()
        )
        if not test:
            raise HTTPException(status_code=404, detail="Public test not found")

        now = datetime.now(timezone.utc)
        if test.start_time and now < test.start_time:
            raise HTTPException(status_code=400, detail="Test not started yet")
        if test.end_time and now > test.end_time:
            raise HTTPException(status_code=400, detail="Test has ended")

        existing = db.query(TestAttempt).filter(
            TestAttempt.test_id == test_id,
            TestAttempt.guest_session_id == guest_session_id,
            TestAttempt.status == AttemptStatus.IN_PROGRESS
        ).first()
        
        if existing:
            return StartAttemptResponse(
                attempt_id=existing.id,
                test_id=existing.test_id,
                started_at=existing.started_at,
                attempt_number=existing.attempt_number
            )

        attempt = TestAttempt(
            test_id=test_id,
            guest_session_id=guest_session_id,
            student_id=None,
            attempt_number=1,
            status=AttemptStatus.IN_PROGRESS,
            started_at=now
        )
        db.add(attempt)
        db.commit()
        db.refresh(attempt)

        return StartAttemptResponse(
            attempt_id=attempt.id,
            test_id=attempt.test_id,
            started_at=attempt.started_at,
            attempt_number=attempt.attempt_number
        )

    # ============================================================
    # 2. SUBMIT ATTEMPT (Reading, Listening, Writing)
    # ============================================================
    async def submit_attempt(
        self,
        db: Session,
        attempt_id: UUID,
        data: SubmitAttemptRequest,
        user_id: UUID,
        background_tasks: Optional[BackgroundTasks] = None,
    ) -> SubmitAttemptResponse:
        # 1. Validate Attempt
        attempt = db.query(TestAttempt).filter(TestAttempt.id == attempt_id).first()
        if not attempt:
            raise HTTPException(404, "Attempt not found")
        if attempt.student_id != user_id:
            raise HTTPException(403, "Not authorized")
        if attempt.status != AttemptStatus.IN_PROGRESS:
            raise HTTPException(400, "Attempt already submitted or expired")

        attempt.submitted_at = datetime.now(timezone.utc)
        attempt.time_taken_seconds = int((attempt.submitted_at - attempt.started_at).total_seconds())

        # Server-side time limit check (120s grace logged; class test > 300s overtime rejected)
        is_late_submission = False
        overtime_seconds = 0
        test_obj = attempt.test
        time_limit_raw = getattr(test_obj, "time_limit_minutes", None) if test_obj is not None else None
        if isinstance(time_limit_raw, (int, float)) and time_limit_raw > 0 and attempt.started_at is not None:
            limit_secs = int(time_limit_raw) * 60
            elapsed_secs = float(attempt.time_taken_seconds)
            if elapsed_secs > limit_secs:
                overtime_seconds = int(elapsed_secs - limit_secs)
            if getattr(test_obj, "class_id", None) is not None and elapsed_secs > limit_secs + 300:
                attempt.status = AttemptStatus.EXPIRED
                db.commit()
                raise APIException(
                    status_code=400,
                    code="ATTEMPT_TIME_EXPIRED",
                    message="Đã quá thời gian làm bài quy định.",
                )
            is_late_submission = elapsed_secs > limit_secs + 120

        # 2. Prepare Data (single query for existing responses — eliminates N+1)
        questions_query = (
            db.query(QuestionBank, TestQuestion.points)
            .join(TestQuestion, TestQuestion.question_id == QuestionBank.id)
            .filter(TestQuestion.test_id == attempt.test_id)
            .all()
        )
        q_map = {q.id: (q, float(pts)) for q, pts in questions_query}
        answers_map = {item.question_id: item for item in data.responses}
        existing_resps_map = {
            r.question_id: r
            for r in db.query(TestResponse).filter(TestResponse.attempt_id == attempt.id).all()
        }

        total_points_earned = 0.0
        max_total_points = 0.0
        is_practice_test = attempt.test is not None and attempt.test.class_id is None
        any_manual_grading_required = False
        question_results: list[QuestionResult] = []
        prepared_items: list[dict[str, Any]] = []
        writing_ai_question_ids: list[UUID] = []

        # 3. Process Each Question
        for q_id, (qb, max_points) in q_map.items():
            submission = answers_map.get(q_id)
            existing_resp = existing_resps_map.get(q_id)

            points_earned = 0.0
            is_correct = None
            auto_graded = False
            flagged = submission.flagged_for_review if submission else False
            student_data = dict(submission.response_data) if submission and isinstance(submission.response_data, dict) else (submission.response_data if submission else None)
            student_text = (submission.response_text or "") if submission else ""

            if QuestionType.is_auto_gradable(qb.question_type):
                auto_graded = True
                if submission and qb.correct_answer:
                    user_answer = student_data.get("selected") if isinstance(student_data, dict) else student_text
                    is_correct = self._check_answer_correctness(
                        user_answer=user_answer,
                        correct_answer=qb.correct_answer,
                        question_type=qb.question_type,
                    )
                    points_earned = max_points if is_correct else 0.0
                total_points_earned += points_earned
                max_total_points += max_points

            elif qb.question_type in (QuestionType.WRITING_TASK_1, QuestionType.WRITING_TASK_2):
                if is_practice_test:
                    auto_graded = True
                else:
                    auto_graded = False
                    any_manual_grading_required = True
                max_total_points += max_points
                if submission and student_text.strip():
                    merged_w = dict(student_data) if isinstance(student_data, dict) else {}
                    merged_w["word_count"] = len(student_text.split())
                    student_data = merged_w
                    writing_ai_question_ids.append(q_id)

            elif qb.question_type in (
                QuestionType.SPEAKING_PART_1,
                QuestionType.SPEAKING_PART_2,
                QuestionType.SPEAKING_PART_3,
            ):
                if is_practice_test:
                    auto_graded = True
                    if existing_resp and existing_resp.ai_points_earned is not None:
                        points_earned = float(existing_resp.ai_points_earned)
                        total_points_earned += points_earned
                else:
                    auto_graded = False
                    any_manual_grading_required = True
                max_total_points += max_points

            prepared_items.append({
                "q_id": q_id,
                "max_points": max_points,
                "submission": submission,
                "existing_resp": existing_resp,
                "points_earned": points_earned,
                "is_correct": is_correct,
                "auto_graded": auto_graded,
                "flagged": flagged,
                "student_data": student_data,
                "student_text": student_text,
            })

        # 3b. Save all responses immediately so HTTP POST returns < 300ms
        for item in prepared_items:
            existing_resp = item["existing_resp"]
            if existing_resp:
                question_results.append(
                    QuestionResult(
                        question_id=item["q_id"],
                        answered=True,
                        is_correct=existing_resp.is_correct,
                        auto_graded=existing_resp.auto_graded,
                        points_earned=float(existing_resp.points_earned or 0),
                        max_points=item["max_points"],
                        band_score=float(existing_resp.ai_band_score) if existing_resp.ai_band_score is not None else None,
                        ai_points_earned=float(existing_resp.ai_points_earned) if existing_resp.ai_points_earned is not None else None,
                        ai_band_score=float(existing_resp.ai_band_score) if existing_resp.ai_band_score is not None else None,
                        ai_rubric_scores=existing_resp.ai_rubric_scores,
                        ai_feedback=existing_resp.ai_feedback,
                    )
                )
            else:
                new_resp = TestResponse(
                    attempt_id=attempt.id,
                    question_id=item["q_id"],
                    response_text=item["student_text"],
                    response_data=item["student_data"],
                    is_correct=item["is_correct"],
                    points_earned=item["points_earned"],
                    auto_graded=item["auto_graded"],
                    flagged_for_review=item["flagged"],
                )
                db.add(new_resp)
                question_results.append(
                    QuestionResult(
                        question_id=item["q_id"],
                        answered=item["submission"] is not None,
                        is_correct=item["is_correct"],
                        auto_graded=item["auto_graded"],
                        points_earned=item["points_earned"],
                        max_points=item["max_points"],
                        band_score=None,
                    )
                )

        db.flush()

        # 4. Async Writing AI Grading queue vs immediate objective finalize
        ai_enabled_for_test = not (
            attempt.test is not None
            and attempt.test.class_id is not None
            and attempt.test.ai_grading_enabled is False
        )
        should_queue_writing = bool(writing_ai_question_ids) and ai_enabled_for_test
        speaking_still_pending = (
            attempt.ai_grading_status in (AIGradingStatus.QUEUED, AIGradingStatus.GRADING)
        )

        if should_queue_writing:
            raw_role = db.query(User.role).filter(User.id == user_id).scalar()
            user_role = raw_role if isinstance(raw_role, (UserRole, str)) else None
            await ai_grader_user_limiter.check_and_consume(user_id, user_role)

            # Calculate preliminary objective totals without finalizing as GRADED yet
            self._recompute_attempt_scores(db, attempt)
            attempt.status = AttemptStatus.SUBMITTED
            attempt.band_score = None
            attempt.passed = None
            attempt.ai_grading_status = AIGradingStatus.QUEUED
            attempt.ai_grading_error = None
            attempt.ai_grading_progress = {
                "total": len(writing_ai_question_ids),
                "completed": 0,
                "failed": 0,
                "stage": "queued",
            }
        elif speaking_still_pending:
            self._recompute_attempt_scores(db, attempt)
            attempt.status = AttemptStatus.SUBMITTED
            attempt.band_score = None
            attempt.passed = None
        else:
            scores_summary = self._recompute_attempt_scores(db, attempt)
            if writing_ai_question_ids and not ai_enabled_for_test:
                attempt.ai_grading_status = AIGradingStatus.NONE
                attempt.ai_grading_error = None
                attempt.ai_grading_progress = None
            if any_manual_grading_required or (writing_ai_question_ids and not ai_enabled_for_test):
                attempt.status = AttemptStatus.SUBMITTED
                attempt.band_score = None
                attempt.passed = None
            else:
                attempt.status = AttemptStatus.GRADED
                attempt.passed = float(attempt.percentage_score or 0.0) >= float(attempt.test.passing_score or 60.0)
                attempt.band_score = scores_summary.get("effective_band")

        audit_service.log(
            db=db,
            user_id=user_id,
            action=AuditAction.SUBMIT,
            table_name="test_attempts",
            record_id=attempt.id,
            new_values={
                "attempt_id": str(attempt.id),
                "student_id": str(attempt.student_id),
                "status": attempt.status.value,
                "ai_grading_status": attempt.ai_grading_status.value if hasattr(attempt.ai_grading_status, "value") else str(attempt.ai_grading_status),
                "total_score": float(attempt.total_score or 0),
                "percentage_score": float(attempt.percentage_score or 0),
                "is_late_submission": is_late_submission,
                "overtime_seconds": overtime_seconds,
            },
        )

        db.commit()
        db.refresh(attempt)

        if should_queue_writing:
            if background_tasks is not None:
                background_tasks.add_task(
                    self._grade_writing_in_background,
                    attempt.id,
                    writing_ai_question_ids,
                    user_id,
                    is_practice_test,
                )
            else:
                import asyncio
                asyncio.create_task(
                    self._grade_writing_in_background(
                        attempt.id,
                        writing_ai_question_ids,
                        user_id,
                        is_practice_test,
                    )
                )

        await recommendation_service.invalidate_student_recommendation_cache(db, user_id)

        ai_feedback = attempt.ai_feedback if isinstance(attempt.ai_feedback, dict) else None
        graded_by = attempt.graded_by if isinstance(attempt.graded_by, UUID) else None
        teacher_feedback = attempt.teacher_feedback if isinstance(attempt.teacher_feedback, str) else None

        return SubmitAttemptResponse(
            attempt_id=attempt.id,
            submitted_at=attempt.submitted_at,
            time_taken_seconds=int((attempt.submitted_at - attempt.started_at).total_seconds()),
            status=attempt.status.value,
            total_score=float(attempt.total_score or 0),
            percentage_score=float(attempt.percentage_score or 0),
            band_score=float(attempt.band_score) if attempt.band_score is not None else None,
            ai_band_score=float(attempt.ai_band_score) if attempt.ai_band_score is not None else None,
            teacher_band_score=float(attempt.teacher_band_score) if attempt.teacher_band_score is not None else None,
            skill_bands=attempt.skill_bands,
            ai_grading_status=attempt.ai_grading_status.value if hasattr(attempt.ai_grading_status, "value") else str(attempt.ai_grading_status),
            ai_grading_error=attempt.ai_grading_error,
            ai_grading_progress=attempt.ai_grading_progress,
            passed=attempt.passed,
            graded_at=attempt.graded_at,
            graded_by=graded_by,
            ai_feedback=ai_feedback,
            teacher_feedback=teacher_feedback,
            question_results=question_results,
        )

    async def _grade_writing_in_background(
        self,
        attempt_id: UUID,
        question_ids: list[UUID],
        user_id: UUID,
        is_practice_test: bool,
    ) -> None:
        """Background task grading Writing essays with live status/progress updates & safe failure handling."""
        from app.core.database import SessionLocal

        db = SessionLocal()
        try:
            attempt = db.query(TestAttempt).filter(TestAttempt.id == attempt_id).first()
            if not attempt:
                return

            total = len(question_ids)
            attempt.ai_grading_status = AIGradingStatus.GRADING
            attempt.ai_grading_error = None
            attempt.ai_grading_progress = {
                "total": total,
                "completed": 0,
                "failed": 0,
                "stage": "grading_writing",
            }
            db.commit()

            questions = db.query(QuestionBank).filter(QuestionBank.id.in_(question_ids)).all()
            q_map = {q.id: q for q in questions}
            test_questions = db.query(TestQuestion).filter(
                TestQuestion.test_id == attempt.test_id,
                TestQuestion.question_id.in_(question_ids),
            ).all()
            points_map = {tq.question_id: float(tq.points) for tq in test_questions}
            resps_map = {
                r.question_id: r
                for r in db.query(TestResponse).filter(
                    TestResponse.attempt_id == attempt_id,
                    TestResponse.question_id.in_(question_ids),
                ).all()
            }

            completed = 0
            failed = 0
            last_error = ""

            for q_id in question_ids:
                qb = q_map.get(q_id)
                resp = resps_map.get(q_id)
                if not qb or not resp or not (resp.response_text or "").strip():
                    failed += 1
                    continue

                task_type = 2 if qb.question_type == QuestionType.WRITING_TASK_2 else 1
                max_pts = points_map.get(q_id, 0.0)
                try:
                    ai_result = await ai_grade_service.ai_grade_writing(
                        question=qb,
                        task_type=task_type,
                        answer=resp.response_text or "",
                    )
                    raw = ai_result.get("raw", {}) if isinstance(ai_result, dict) else {}
                    ai_band = round_ielts_band(float(raw.get("overallScore", 0.0)))
                    criteria = raw.get("criteriaScores", {}) or raw.get("rubricScores", {}) or {}
                    norm_rubric = normalize_rubric_scores(criteria, "writing")

                    resp.ai_band_score = ai_band
                    resp.ai_rubric_scores = norm_rubric
                    resp.ai_feedback = raw.get("detailedFeedback")
                    ai_pts = round((ai_band / 9.0) * max_pts, 2) if ai_band > 0 else 0.0
                    resp.ai_points_earned = ai_pts

                    if is_practice_test:
                        resp.points_earned = ai_pts
                        resp.band_score = ai_band
                        resp.rubric_scores = norm_rubric

                    merged_data: dict[str, Any] = dict(resp.response_data) if isinstance(resp.response_data, dict) else {}
                    merged_data["word_count"] = len((resp.response_text or "").split())
                    if isinstance(raw.get("shortFeedback"), dict):
                        merged_data["short_feedback"] = raw.get("shortFeedback")
                    if isinstance(raw.get("imageDescription"), str):
                        merged_data["image_description"] = raw.get("imageDescription")
                    if isinstance(raw.get("corrections"), list):
                        merged_data["corrections"] = raw.get("corrections")
                    if isinstance(raw.get("languageUpgrades"), list):
                        merged_data["language_upgrades"] = raw.get("languageUpgrades")
                    if isinstance(raw.get("upgradedVersion"), str):
                        merged_data["upgraded_version"] = raw.get("upgradedVersion")
                    if isinstance(raw.get("feedbackSource"), str):
                        merged_data["feedback_source"] = raw.get("feedbackSource")
                    resp.response_data = merged_data
                    completed += 1
                except Exception as exc:
                    failed += 1
                    last_error = str(exc)

                attempt.ai_grading_progress = {
                    "total": total,
                    "completed": completed,
                    "failed": failed,
                    "stage": "grading_writing",
                }
                db.commit()

            # Finalize status safely — NEVER stamp 0.0 GRADED when AI failed
            if completed == 0 and failed > 0:
                await ai_grader_user_limiter.rollback(user_id)
                attempt.ai_grading_status = AIGradingStatus.FAILED
                attempt.ai_grading_error = (last_error or "AI grading failed")[:500]
                attempt.ai_grading_progress = {
                    "total": total,
                    "completed": 0,
                    "failed": failed,
                    "stage": "failed",
                }
                attempt.status = AttemptStatus.SUBMITTED
            elif failed > 0:
                attempt.ai_grading_status = AIGradingStatus.PARTIAL
                attempt.ai_grading_error = (last_error or f"{failed}/{total} câu chấm AI thất bại")[:500]
                attempt.ai_grading_progress = {
                    "total": total,
                    "completed": completed,
                    "failed": failed,
                    "stage": "partial",
                }
                self._recompute_attempt_scores(db, attempt)
                attempt.status = AttemptStatus.SUBMITTED
            else:
                attempt.ai_grading_status = AIGradingStatus.COMPLETED
                attempt.ai_grading_error = None
                attempt.ai_grading_progress = {
                    "total": total,
                    "completed": completed,
                    "failed": 0,
                    "stage": "completed",
                }
                scores_summary = self._recompute_attempt_scores(db, attempt)
                if is_practice_test:
                    test_obj = db.query(Test).filter(Test.id == attempt.test_id).first()
                    passing = float(test_obj.passing_score or 60.0) if test_obj else 60.0
                    attempt.status = AttemptStatus.GRADED
                    attempt.passed = float(attempt.percentage_score or 0.0) >= passing
                    attempt.band_score = scores_summary.get("effective_band")

            db.commit()
            await recommendation_service.invalidate_student_recommendation_cache(db, attempt.student_id)
        except Exception as exc:
            print(f"Error in background writing grading task for attempt {attempt_id}: {exc}")
            try:
                attempt = db.query(TestAttempt).filter(TestAttempt.id == attempt_id).first()
                if attempt:
                    attempt.ai_grading_status = AIGradingStatus.FAILED
                    attempt.ai_grading_error = str(exc)[:500]
                    attempt.status = AttemptStatus.SUBMITTED
                    db.commit()
            except Exception:
                db.rollback()
        finally:
            db.close()

    async def submit_guest_attempt(
        self, 
        db: Session, 
        attempt_id: UUID, 
        data: SubmitAttemptRequest,
        guest_session_id: str,
        ip_address: str = "unknown"
    ) -> GuestSubmitAttemptResponse:
        
        # 1. Validate Attempt
        attempt = db.query(TestAttempt).filter(TestAttempt.id == attempt_id).first()
        if not attempt:
            raise HTTPException(404, "Attempt not found")
        if attempt.guest_session_id != guest_session_id:
            raise HTTPException(403, "Not authorized")
        if attempt.status != AttemptStatus.IN_PROGRESS:
            raise HTTPException(400, "Attempt already submitted or expired")

        attempt.submitted_at = datetime.now(timezone.utc)
        attempt.time_taken_seconds = int((attempt.submitted_at - attempt.started_at).total_seconds())

        # Server-side time limit check (120s grace logged; class test > 300s overtime rejected)
        is_late_submission = False
        overtime_seconds = 0
        test_obj = attempt.test
        time_limit_raw = getattr(test_obj, "time_limit_minutes", None) if test_obj is not None else None
        if isinstance(time_limit_raw, (int, float)) and time_limit_raw > 0 and attempt.started_at is not None:
            limit_secs = int(time_limit_raw) * 60
            elapsed_secs = float(attempt.time_taken_seconds)
            if elapsed_secs > limit_secs:
                overtime_seconds = int(elapsed_secs - limit_secs)
            if getattr(test_obj, "class_id", None) is not None and elapsed_secs > limit_secs + 300:
                attempt.status = AttemptStatus.EXPIRED
                db.commit()
                raise APIException(
                    status_code=400,
                    code="ATTEMPT_TIME_EXPIRED",
                    message="Đã quá thời gian làm bài quy định.",
                )
            is_late_submission = elapsed_secs > limit_secs + 120
        
        # 2. Prepare Data
        questions_query = (
            db.query(QuestionBank, TestQuestion.points)
            .join(TestQuestion, TestQuestion.question_id == QuestionBank.id)
            .filter(TestQuestion.test_id == attempt.test_id)
            .all()
        )
        
        q_map = {q.id: (q, float(pts)) for q, pts in questions_query}
        answers_map = {item.question_id: item for item in data.responses}

        total_points_earned = 0.0
        max_total_points = 0.0
        any_manual_grading_required = False
        
        # Trữ lại các task AI grading để await
        import asyncio
        import json
        grading_tasks = []
        grading_context = []

        # 3. Process Each Question
        for q_id, (qb, max_points) in q_map.items():
            submission = answers_map.get(q_id)
            existing_resp = db.query(TestResponse).filter(
                TestResponse.attempt_id == attempt.id,
                TestResponse.question_id == q_id
            ).first()
            
            points_earned = 0.0
            is_correct = None
            auto_graded = False
            flagged = submission.flagged_for_review if submission else False
            student_data = submission.response_data if submission else None
            student_text = submission.response_text if submission else ""
            
            ai_feedback = None

            # AUTO GRADING ONLY (Guest is only for public tests, usually just Reading/Listening)
            if QuestionType.is_auto_gradable(qb.question_type):
                auto_graded = True
                if submission and qb.correct_answer:
                    user_answer = None
                    if isinstance(student_data, dict):
                        user_answer = student_data.get("selected")
                    else:
                        user_answer = student_text
                    
                    is_correct = self._check_answer_correctness(
                        user_answer=user_answer,
                        correct_answer=qb.correct_answer,
                        question_type=qb.question_type
                    )
                    points_earned = max_points if is_correct else 0.0
                
                total_points_earned += points_earned
                max_total_points += max_points

            elif qb.question_type in [QuestionType.WRITING_TASK_1, QuestionType.WRITING_TASK_2]:
                if student_text:
                    task = ai_grade_service.ai_grade_writing(qb, 1 if qb.question_type == QuestionType.WRITING_TASK_1 else 2, student_text)
                    grading_tasks.append(task)
                    grading_context.append((q_id, max_points))
                else:
                    auto_graded = True
                max_total_points += max_points

            elif qb.question_type in [
                QuestionType.SPEAKING_PART_1, 
                QuestionType.SPEAKING_PART_2, 
                QuestionType.SPEAKING_PART_3
            ]:
                audio_url = student_data.get("audio_url") if isinstance(student_data, dict) else None
                if audio_url:
                    task = ai_grade_service.ai_grade_speaking(qb, audio_url)
                    grading_tasks.append(task)
                    grading_context.append((q_id, max_points))
                else:
                    auto_graded = True
                max_total_points += max_points

            if not existing_resp:
                new_resp = TestResponse(
                    attempt_id=attempt.id,
                    question_id=q_id,
                    response_text=student_text,
                    response_data=student_data,
                    is_correct=is_correct,
                    points_earned=points_earned,
                    auto_graded=auto_graded,
                    flagged_for_review=flagged,
                    ai_feedback=ai_feedback
                )
                db.add(new_resp)
                db.flush()

        # Thực thi AI grading cho Guest (chỉ tiêu thụ quota khi có câu Writing/Speaking cần AI chấm)
        if grading_tasks:
            await guest_ai_grader_ip_limiter.check_and_consume(identifier=ip_address, role=None)
            results = await asyncio.gather(*grading_tasks, return_exceptions=True)
            if all(isinstance(r, Exception) for r in results):
                await guest_ai_grader_ip_limiter.rollback(ip_address)
            for i, result in enumerate(results):
                q_id, max_pts = grading_context[i]
                resp = db.query(TestResponse).filter(TestResponse.attempt_id == attempt.id, TestResponse.question_id == q_id).first()
                if resp:
                    if isinstance(result, Exception):
                        resp.ai_feedback = f"AI grading failed: {result}"
                        any_manual_grading_required = True
                    else:
                        raw_data = result.get("raw", {}) if isinstance(result, dict) else {}
                        resp.ai_feedback = str(raw_data.get("detailedFeedback") or "")
                        resp.auto_graded = True
                        if "overallScore" in raw_data:
                            band = round_ielts_band(float(raw_data["overallScore"]))
                            resp.ai_band_score = band
                            resp.band_score = band
                            resp.ai_points_earned = round((band / 9.0) * max_pts, 2)
                            resp.points_earned = resp.ai_points_earned
                            total_points_earned += resp.points_earned

                        criteria = raw_data.get("criteriaScores") or raw_data.get("rubricScores") or {}
                        if isinstance(criteria, dict) and criteria:
                            skill_guess = "speaking" if "pronunciation" in criteria or "fluencyCoherence" in criteria or "fluency_coherence" in criteria else "writing"
                            norm_rubric = normalize_rubric_scores(criteria, skill_guess)
                            resp.ai_rubric_scores = norm_rubric
                            resp.rubric_scores = norm_rubric

                        if isinstance(raw_data, dict) and raw_data:
                            merged_data = dict(resp.response_data) if isinstance(resp.response_data, dict) else {}
                            if resp.response_text:
                                merged_data["word_count"] = len(resp.response_text.split())
                            if isinstance(raw_data.get("shortFeedback"), dict):
                                merged_data["short_feedback"] = raw_data.get("shortFeedback")
                            if isinstance(raw_data.get("imageDescription"), str):
                                merged_data["image_description"] = raw_data.get("imageDescription")
                            if isinstance(raw_data.get("corrections"), list):
                                merged_data["corrections"] = raw_data.get("corrections")
                            if isinstance(raw_data.get("languageUpgrades"), list):
                                merged_data["language_upgrades"] = raw_data.get("languageUpgrades")
                            if isinstance(raw_data.get("upgradedVersion"), str):
                                merged_data["upgraded_version"] = raw_data.get("upgradedVersion")
                            resp.response_data = merged_data

        # Finalize Attempt Status & Score
        self.finalize_score(attempt, total_points_earned, max_total_points, any_manual_grading_required)

        db.commit()
        db.refresh(attempt)

        return self._build_guest_attempt_summary(db, attempt)

    def _build_guest_attempt_summary(
        self,
        db: Session,
        attempt: TestAttempt,
    ) -> GuestSubmitAttemptResponse:
        test_obj = (
            db.query(Test)
            .options(joinedload(Test.sections))
            .filter(Test.id == attempt.test_id)
            .first()
        )
        responses = (
            db.query(TestResponse)
            .filter(TestResponse.attempt_id == attempt.id)
            .all()
        )

        primary_skill: Optional[str] = None
        if test_obj and test_obj.sections:
            sorted_sections = sorted(
                test_obj.sections,
                key=lambda sec: getattr(sec, "order_number", 0) or 0,
            )
            if sorted_sections:
                primary_skill = self._safe_enum_str(
                    getattr(sorted_sections[0], "skill_area", None)
                )

        total_questions = len(responses)
        correct_count = 0
        incorrect_count = 0
        unanswered_count = 0
        for resp in responses:
            has_text = bool(resp.response_text and str(resp.response_text).strip())
            has_data = bool(resp.response_data)
            is_answered = has_text or has_data
            if not is_answered:
                unanswered_count += 1
            elif resp.is_correct is True:
                correct_count += 1
            elif resp.is_correct is False:
                incorrect_count += 1

        submitted_at = attempt.submitted_at or attempt.started_at
        time_taken = (
            attempt.time_taken_seconds
            if attempt.time_taken_seconds is not None
            else (
                int((submitted_at - attempt.started_at).total_seconds())
                if submitted_at and attempt.started_at
                else 0
            )
        )

        return GuestSubmitAttemptResponse(
            attempt_id=attempt.id,
            submitted_at=submitted_at,
            time_taken_seconds=max(0, int(time_taken)),
            status=attempt.status.value,
            total_score=float(attempt.total_score or 0),
            percentage_score=float(attempt.percentage_score or 0),
            band_score=float(attempt.band_score) if attempt.band_score else None,
            passed=attempt.passed,
            test_title=self._safe_str(getattr(test_obj, "title", None)) if test_obj else None,
            primary_skill=primary_skill,
            total_questions=total_questions,
            correct_count=correct_count,
            incorrect_count=incorrect_count,
            unanswered_count=unanswered_count,
        )

    def get_guest_attempt_summary(self, db: Session, attempt_id: UUID, guest_session_id: str) -> GuestSubmitAttemptResponse:
        attempt = db.query(TestAttempt).filter(TestAttempt.id == attempt_id).first()
        if not attempt:
            raise HTTPException(404, "Attempt not found")
        if attempt.guest_session_id != guest_session_id:
            raise HTTPException(403, "Not authorized to view this attempt")

        return self._build_guest_attempt_summary(db, attempt)

    # ============================================================
    # 4. GET ATTEMPT DETAIL
    # ============================================================
    def get_attempt_detail(
        self,
        db: Session,
        attempt_id: UUID,
        user_id: UUID,
        viewer_role: Optional[UserRole] = None,
    ) -> TestAttemptDetailResponse:
        """
        Get detailed attempt information including all responses
        """
        # 1. Load attempt with test info
        attempt = db.query(TestAttempt).options(
            joinedload(TestAttempt.test),
            joinedload(TestAttempt.responses).joinedload(TestResponse.question)
        ).filter(TestAttempt.id == attempt_id).first()
        
        if not attempt:
            raise HTTPException(404, "Attempt not found")
        
        # 2. Authorization
        if attempt.student_id != user_id:
            raise HTTPException(403, "Not authorized to view this attempt")

        mask_freemium_details = viewer_role in (UserRole.GUEST, UserRole.GUEST_STUDENT)
        return self._build_full_attempt_response(
            db=db,
            attempt=attempt,
            mask_freemium_details=mask_freemium_details,
        )
    
    def get_attempt_detail_for_teacher(
        self,
        db: Session,
        attempt_id: UUID,
        viewer_id: Optional[UUID] = None,
        viewer_role: Optional[UserRole] = None,
    ):
        attempt = db.query(TestAttempt).options(
            joinedload(TestAttempt.test),
            joinedload(TestAttempt.responses).joinedload(TestResponse.question)
        ).filter(TestAttempt.id == attempt_id).first()

        if not attempt:
            raise HTTPException(404, "Attempt not found")

        if viewer_id is not None and viewer_role is not None:
            from types import SimpleNamespace
            from app.repositories.test_repository import test_repository
            test_repository.assert_teacher_can_access_attempt(
                db, attempt, SimpleNamespace(id=viewer_id, role=viewer_role)
            )

        return self._build_full_attempt_response(db=db, attempt=attempt, is_teacher_view=True)

    @staticmethod
    def _coerce_paraphrase_pairs(raw_pairs: Any) -> list[ParaphrasePairSchema]:
        if not isinstance(raw_pairs, list):
            return []
        cleaned: list[ParaphrasePairSchema] = []
        for item in raw_pairs[:5]:
            if not isinstance(item, dict):
                continue
            in_q = str(item.get("in_question") or "").strip()
            in_p = str(item.get("in_passage") or "").strip()
            if not in_q or not in_p:
                continue
            note_raw = item.get("note")
            note = str(note_raw).strip() if isinstance(note_raw, str) and note_raw.strip() else None
            cleaned.append(ParaphrasePairSchema(in_question=in_q, in_passage=in_p, note=note))
        return cleaned

    def _extract_structured_explanation(
        self,
        qb: Optional[QuestionBank],
        resp: TestResponse,
    ) -> Optional[DetailedQuestionExplanationResponse]:
        """Đọc giải thích có sẵn (do giáo viên lưu khi tạo/sửa đề hoặc AI đã cache trong lượt thi)."""
        raw_struct: Optional[dict[str, Any]] = None
        raw_extra = getattr(qb, "extra_metadata", None) if qb is not None else None
        if isinstance(raw_extra, dict):
            candidate = raw_extra.get("structured_explanation")
            if isinstance(candidate, dict):
                raw_struct = candidate

        if raw_struct is None:
            resp_data = getattr(resp, "response_data", None)
            if isinstance(resp_data, dict):
                candidate = resp_data.get("ai_explanation")
                if isinstance(candidate, dict):
                    raw_struct = candidate

        if not raw_struct:
            return None

        why_correct = self._safe_str(raw_struct.get("why_correct"))
        summary = self._safe_str(raw_struct.get("summary"))
        evidence_quote = self._safe_str(raw_struct.get("evidence_quote"))
        pairs = self._coerce_paraphrase_pairs(raw_struct.get("paraphrase_pairs"))

        if not (why_correct or summary or evidence_quote or pairs):
            return None

        return DetailedQuestionExplanationResponse(
            question_id=resp.question_id,
            summary=summary or "Phân tích đáp án và dẫn chứng chi tiết.",
            evidence_quote=evidence_quote,
            evidence_location=self._safe_str(raw_struct.get("evidence_location")),
            evidence_translation=self._safe_str(raw_struct.get("evidence_translation")),
            paraphrase_pairs=pairs,
            why_correct=why_correct or summary or "",
            why_wrong=self._safe_str(raw_struct.get("why_wrong")),
            exam_tip=self._safe_str(raw_struct.get("exam_tip")),
            cached=True,
        )

    @staticmethod
    def _format_options_for_prompt(options: Any) -> str:
        if isinstance(options, list):
            lines = []
            for idx, opt in enumerate(options):
                if isinstance(opt, dict):
                    key = opt.get("key") or opt.get("id") or opt.get("label") or chr(65 + idx)
                    text = opt.get("text") or opt.get("content") or opt.get("value") or ""
                    lines.append(f"- {key}: {text}")
            return "\n".join(lines)
        if isinstance(options, dict):
            return "\n".join(f"- {k}: {v}" for k, v in options.items())
        return ""

    async def explain_attempt_question(
        self,
        db: Session,
        attempt_id: UUID,
        question_id: UUID,
        user_id: UUID,
        user_role: Optional[UserRole] = None,
        force_refresh: bool = False,
    ) -> DetailedQuestionExplanationResponse:
        attempt = (
            db.query(TestAttempt)
            .options(
                joinedload(TestAttempt.test),
                joinedload(TestAttempt.responses).joinedload(TestResponse.question),
            )
            .filter(TestAttempt.id == attempt_id)
            .first()
        )
        if not attempt:
            raise HTTPException(404, "Attempt not found")

        staff_roles = (
            UserRole.TEACHER,
            UserRole.OFFICE_ADMIN,
            UserRole.CENTER_ADMIN,
            UserRole.SYSTEM_ADMIN,
        )
        is_staff = user_role in staff_roles
        if attempt.student_id != user_id and not is_staff:
            raise HTTPException(403, "Not authorized to view this attempt")

        if attempt.status == AttemptStatus.IN_PROGRESS and not is_staff:
            raise HTTPException(400, "Cannot view explanation while attempt is in progress")

        test_obj = attempt.test if hasattr(attempt, "test") and attempt.test else None
        show_results = getattr(test_obj, "show_results_immediately", True) if test_obj else True
        if attempt.status == AttemptStatus.SUBMITTED and show_results is False and not is_staff:
            raise HTTPException(403, "Explanations are locked until grading completes")

        resp: Optional[TestResponse] = next(
            (r for r in (attempt.responses or []) if r.question_id == question_id),
            None,
        )
        if resp is None:
            resp = (
                db.query(TestResponse)
                .options(joinedload(TestResponse.question))
                .filter(
                    TestResponse.attempt_id == attempt_id,
                    TestResponse.question_id == question_id,
                )
                .first()
            )
        if resp is None:
            raise HTTPException(404, "Question response not found in this attempt")

        if not force_refresh:
            pre_saved = self._extract_structured_explanation(
                resp.question if hasattr(resp, "question") and resp.question else None,
                resp,
            )
            if pre_saved is not None and pre_saved.why_correct:
                return pre_saved

        existing_data = resp.response_data if isinstance(resp.response_data, dict) else {}

        tq = (
            db.query(TestQuestion)
            .options(
                joinedload(TestQuestion.group)
                .joinedload(QuestionGroup.part)
                .joinedload(TestSectionPart.passage),
                joinedload(TestQuestion.group)
                .joinedload(QuestionGroup.part)
                .joinedload(TestSectionPart.test_section),
            )
            .filter(
                TestQuestion.test_id == attempt.test_id,
                TestQuestion.question_id == question_id,
            )
            .first()
        )
        qb = resp.question if hasattr(resp, "question") and resp.question else None
        if qb is None:
            qb = db.query(QuestionBank).filter(QuestionBank.id == question_id).first()

        group = getattr(tq, "group", None) if tq is not None else None
        part = getattr(group, "part", None) if group is not None else None
        passage = getattr(part, "passage", None) if part is not None else None

        question_text = self._safe_str(getattr(qb, "question_text", None)) or ""
        q_type = self._safe_enum_str(getattr(qb, "question_type", None)) or "question"
        correct_answer = self._safe_str(getattr(qb, "correct_answer", None)) or ""
        author_explanation = self._safe_str(getattr(qb, "explanation", None)) or ""
        passage_title = self._safe_str(getattr(passage, "title", None)) or ""
        passage_content = (self._safe_str(getattr(passage, "text_content", None)) or "")[:9000]
        options_text = self._format_options_for_prompt(getattr(qb, "options", None) if qb else None)

        selected_val = existing_data.get("selected")
        if isinstance(selected_val, list):
            student_answer = ", ".join(str(x).strip() for x in selected_val if str(x).strip())
        elif isinstance(selected_val, str) and selected_val.strip():
            student_answer = selected_val.strip()
        else:
            student_answer = (resp.response_text or "").strip()

        status_label = (
            "ĐÚNG"
            if resp.is_correct is True
            else ("BỎ QUA" if not student_answer else "CHƯA ĐÚNG")
        )

        prompt = (
            "Bạn là giảng viên IELTS 8.5 đang chữa chi tiết từng câu Reading/Listening cho học viên Việt Nam.\n"
            f"- Dạng câu hỏi: {q_type}\n"
            f"- Câu hỏi: {question_text}\n"
            + (f"- Các phương án:\n{options_text}\n" if options_text else "")
            + f"- Đáp án đúng: {correct_answer or '(không rõ)'}\n"
            + f"- Câu trả lời của học viên: {student_answer or '(bỏ trống)'} (Trạng thái: {status_label})\n"
            + (f"- Ghi chú gốc của tác giả đề: {author_explanation}\n" if author_explanation else "")
            + (
                f"- Bài đọc / Transcript ({passage_title or 'Nội dung'}):\n\"\"\"\n{passage_content}\n\"\"\"\n"
                if passage_content
                else "- Bài đọc / Transcript: (không có văn bản đi kèm)\n"
            )
            + "\nYêu cầu TRẢ VỀ DUY NHẤT JSON THUẦN (không markdown code block) theo schema:\n"
            "{\n"
            '  "summary": "1 câu tóm tắt cốt lõi bằng tiếng Việt",\n'
            '  "evidence_quote": "Trích NGUYÊN VĂN 1 câu hoặc mệnh đề tiếng Anh từ Bài đọc/Transcript ở trên chứng minh đáp án (copy từng ký tự, không sửa chữ, không thêm dấu ...; null nếu không có bài đọc)",\n'
            '  "evidence_location": "Vị trí đoạn trong bài, ví dụ: Đoạn 2 (null nếu không có bài đọc)",\n'
            '  "evidence_translation": "Dịch nghĩa tiếng Việt tự nhiên của evidence_quote (null nếu không có)",\n'
            '  "paraphrase_pairs": [{"in_question": "cụm trong câu hỏi/đáp án", "in_passage": "cụm tương ứng trong bài", "note": "ghi chú ngắn"}],\n'
            '  "why_correct": "Lập luận chi tiết bằng tiếng Việt vì sao đáp án đúng khớp với dẫn chứng",\n'
            '  "why_wrong": "Phân tích lỗi/bẫy cụ thể của phương án học viên đã chọn hoặc bẫy thường gặp ở câu này bằng tiếng Việt",\n'
            '  "exam_tip": "1 mẹo thực chiến ngắn bằng tiếng Việt cho dạng câu hỏi này"\n'
            "}"
        )

        ai_payload: Optional[dict[str, Any]] = None
        try:
            raw = await call_gemini_json(prompt, temperature=0.2, timeout=25.0)
            if isinstance(raw, dict) and raw.get("why_correct"):
                ai_payload = {
                    "summary": str(raw.get("summary") or f"Đáp án đúng là {correct_answer}.").strip(),
                    "evidence_quote": self._safe_str(raw.get("evidence_quote")),
                    "evidence_location": self._safe_str(raw.get("evidence_location")),
                    "evidence_translation": self._safe_str(raw.get("evidence_translation")),
                    "paraphrase_pairs": [
                        p.model_dump()
                        for p in self._coerce_paraphrase_pairs(raw.get("paraphrase_pairs"))
                    ],
                    "why_correct": str(raw.get("why_correct")).strip(),
                    "why_wrong": self._safe_str(raw.get("why_wrong")),
                    "exam_tip": self._safe_str(raw.get("exam_tip")),
                }
        except Exception:
            ai_payload = None

        if ai_payload is None:
            fallback_why = (
                author_explanation
                or f"Đáp án chính xác của câu hỏi này là \"{correct_answer}\". Hãy đối chiếu các từ khóa chính với câu chứa thông tin trong bài đọc/transcript."
            )
            fallback_wrong = (
                f"Bạn đã chọn \"{student_answer}\", phương án này khác với thông tin được xác nhận trong bài."
                if student_answer and resp.is_correct is False
                else None
            )
            return DetailedQuestionExplanationResponse(
                question_id=question_id,
                summary=f"Đáp án đúng: {correct_answer}" if correct_answer else "Xem lại đối chiếu đáp án",
                evidence_quote=None,
                evidence_location=None,
                evidence_translation=None,
                paraphrase_pairs=[],
                why_correct=fallback_why,
                why_wrong=fallback_wrong,
                exam_tip="Gạch chân từ khóa đặc biệt (tên riêng, số liệu, từ phủ định) trước khi dò lại vị trí dẫn chứng.",
                cached=False,
            )

        updated_data = dict(existing_data)
        updated_data["ai_explanation"] = ai_payload
        resp.response_data = updated_data
        db.commit()

        return DetailedQuestionExplanationResponse(
            question_id=question_id,
            summary=ai_payload["summary"],
            evidence_quote=ai_payload["evidence_quote"],
            evidence_location=ai_payload["evidence_location"],
            evidence_translation=ai_payload["evidence_translation"],
            paraphrase_pairs=self._coerce_paraphrase_pairs(ai_payload["paraphrase_pairs"]),
            why_correct=ai_payload["why_correct"],
            why_wrong=ai_payload["why_wrong"],
            exam_tip=ai_payload["exam_tip"],
            cached=False,
        )

    
    def list_attempts_for_teacher(
        self,
        db: Session,
        test_id: UUID,
        user_id: UUID,
        user_role: UserRole = None,
        skip: int = 0,    
        limit: int = 20   
    ):
        # ============================================================
        # 1. KIỂM TRA SỰ TỒN TẠI VÀ QUYỀN SỞ HỮU CỦA TEST
        # ============================================================
        test = db.query(Test).filter(Test.id == test_id, Test.deleted_at.is_(None)).first()
        
        if not test:
            raise APIException(
                status_code=404, 
                code="TEST_NOT_FOUND", 
                message="Bài thi không tồn tại hoặc đã bị xóa."
            )

        if user_role == UserRole.TEACHER:
            is_authorized = (test.created_by == user_id)
            if not is_authorized and test.class_id:
                cls = db.query(Class).filter(Class.id == test.class_id).first()
                if cls and (
                    cls.teacher_id == user_id
                    or cls.substitute_teacher_id == user_id
                    or cls.ta_id == user_id
                ):
                    is_authorized = True
            if not is_authorized:
                raise APIException(
                    status_code=403, 
                    code="FORBIDDEN_TEST_ACCESS", 
                    message="Bạn không có quyền xem danh sách làm bài của bài thi không do bạn tạo hoặc không thuộc lớp học bạn giảng dạy."
                )

        # ============================================================
        # 2. KHỞI TẠO BASE QUERY 
        # ============================================================
        base_query = (
            db.query(
                TestAttempt,
                User.first_name,
                User.last_name
            )
            .join(User, User.id == TestAttempt.student_id)
            .filter(
                TestAttempt.test_id == test_id,
                TestAttempt.deleted_at.is_(None)
            )
        )

        # ============================================================
        # 3. ĐẾM TỔNG SỐ VÀ TÍNH METADATA
        # ============================================================
        total = base_query.count()
        page = (skip // limit) + 1 if limit > 0 else 1
        total_pages = math.ceil(total / limit) if limit > 0 else 1

        meta = PaginationMetadata(
            page=page, limit=limit, total=total, total_pages=total_pages
        )

        # ============================================================
        # 4. TRUY VẤN DỮ LIỆU CÓ PHÂN TRANG
        # ============================================================
        rows = (
            base_query
            .order_by(TestAttempt.started_at.desc())
            .offset(skip)
            .limit(limit)
            .all()
        )

        # ============================================================
        # 5. CHUẨN HÓA DATA THEO SCHemas
        # ============================================================
        results = []
        for attempt, first_name, last_name in rows:
            results.append(TestAttemptSummaryResponse(
                id=attempt.id,
                student_id=attempt.student_id,
                student_name=f"{first_name} {last_name}".strip(),
                status=attempt.status.value if hasattr(attempt.status, 'value') else attempt.status,
                score=attempt.band_score,
                started_at=attempt.started_at,
                submitted_at=attempt.submitted_at,
            ))

        return PaginationResponse(
            data=results,
            meta=meta
        )

    def list_my_attempts(
        self,
        db: Session,
        test_id: UUID,
        student_id: UUID
    ) -> list[TestAttemptSummaryResponse]:
        rows = (
            db.query(
                TestAttempt,
                User.first_name,
                User.last_name
            )
            .join(User, User.id == TestAttempt.student_id)
            .filter(
                TestAttempt.test_id == test_id,
                TestAttempt.student_id == student_id,
                TestAttempt.deleted_at.is_(None)
            )
            .order_by(TestAttempt.started_at.desc())
            .all()
        )
        results = []
        for attempt, first_name, last_name in rows:
            results.append(TestAttemptSummaryResponse(
                id=attempt.id,
                student_id=attempt.student_id,
                student_name=f"{first_name} {last_name}".strip(),
                status=attempt.status.value if hasattr(attempt.status, 'value') else attempt.status,
                score=attempt.band_score,
                started_at=attempt.started_at,
                submitted_at=attempt.submitted_at,
            ))
        return results

    def list_student_attempts_history(
        self,
        db: Session,
        student_id: UUID
    ) -> list[TestAttemptHistoryResponse]:
        rows = (
            db.query(
                TestAttempt,
                Test.title,
                Test.time_limit_minutes,
            )
            .join(Test, Test.id == TestAttempt.test_id)
            .filter(
                TestAttempt.student_id == student_id,
                TestAttempt.deleted_at.is_(None),
                Test.deleted_at.is_(None),
            )
            .order_by(TestAttempt.started_at.desc())
            .all()
        )
        test_ids = list({attempt.test_id for attempt, _, _ in rows})
        skill_map: dict[UUID, Optional[str]] = {}
        if test_ids:
            sections = (
                db.query(TestSection.test_id, TestSection.skill_area)
                .filter(
                    TestSection.test_id.in_(test_ids),
                    TestSection.deleted_at.is_(None),
                )
                .order_by(TestSection.order_number.asc())
                .all()
            )
            for t_id, s_area in sections:
                if t_id not in skill_map:
                    skill_map[t_id] = self._safe_enum_str(s_area)

        results = []
        for attempt, test_title, time_limit_minutes in rows:
            results.append(TestAttemptHistoryResponse(
                id=attempt.id,
                test_id=attempt.test_id,
                test_title=test_title,
                status=attempt.status.value if hasattr(attempt.status, 'value') else attempt.status,
                score=float(attempt.band_score) if attempt.band_score is not None else None,
                started_at=attempt.started_at,
                submitted_at=attempt.submitted_at,
                time_limit_minutes=self._safe_int(time_limit_minutes),
                skill=skill_map.get(attempt.test_id),
            ))
        return results

    def cancel_attempt(
        self,
        db: Session,
        attempt_id: UUID,
        user_id: UUID,
    ) -> dict[str, str]:
        attempt = (
            db.query(TestAttempt)
            .filter(TestAttempt.id == attempt_id, TestAttempt.deleted_at.is_(None))
            .first()
        )
        if not attempt:
            raise HTTPException(404, "Attempt not found")
        if attempt.student_id != user_id:
            raise HTTPException(403, "Not authorized to cancel this attempt")
        if attempt.status != AttemptStatus.IN_PROGRESS:
            raise HTTPException(400, "Only in-progress attempts can be cancelled")

        attempt.status = AttemptStatus.CANCELLED
        db.commit()
        return {
            "attempt_id": str(attempt.id),
            "status": AttemptStatus.CANCELLED.value,
        }

    def get_active_guest_attempt(
        self,
        db: Session,
        guest_session_id: str,
    ) -> Optional[TestAttemptHistoryResponse]:
        row = (
            db.query(TestAttempt, Test.title, Test.time_limit_minutes)
            .join(Test, Test.id == TestAttempt.test_id)
            .filter(
                TestAttempt.guest_session_id == guest_session_id,
                TestAttempt.status == AttemptStatus.IN_PROGRESS,
                TestAttempt.deleted_at.is_(None),
                Test.deleted_at.is_(None),
            )
            .order_by(TestAttempt.started_at.desc())
            .first()
        )
        if not row:
            return None
        attempt, test_title, time_limit_minutes = row
        section = (
            db.query(TestSection.skill_area)
            .filter(
                TestSection.test_id == attempt.test_id,
                TestSection.deleted_at.is_(None),
            )
            .order_by(TestSection.order_number.asc())
            .first()
        )
        skill = self._safe_enum_str(section[0]) if section else None
        return TestAttemptHistoryResponse(
            id=attempt.id,
            test_id=attempt.test_id,
            test_title=test_title,
            status=AttemptStatus.IN_PROGRESS.value,
            score=None,
            started_at=attempt.started_at,
            submitted_at=attempt.submitted_at,
            time_limit_minutes=self._safe_int(time_limit_minutes),
            skill=skill,
        )

    def cancel_guest_attempt(
        self,
        db: Session,
        attempt_id: UUID,
        guest_session_id: str,
    ) -> dict[str, str]:
        attempt = (
            db.query(TestAttempt)
            .filter(TestAttempt.id == attempt_id, TestAttempt.deleted_at.is_(None))
            .first()
        )
        if not attempt:
            raise HTTPException(404, "Attempt not found")
        if attempt.guest_session_id != guest_session_id:
            raise HTTPException(403, "Invalid guest session ID")
        if attempt.status != AttemptStatus.IN_PROGRESS:
            raise HTTPException(400, "Only in-progress attempts can be cancelled")

        attempt.status = AttemptStatus.CANCELLED
        db.commit()
        return {
            "attempt_id": str(attempt.id),
            "status": AttemptStatus.CANCELLED.value,
        }

    def list_guest_attempts_history(
        self,
        db: Session,
        guest_session_id: str,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List unauthenticated guest test attempts ordered by started_at DESC."""
        rows = (
            db.query(
                TestAttempt,
                Test.title,
                Test.time_limit_minutes,
            )
            .join(Test, Test.id == TestAttempt.test_id)
            .filter(
                TestAttempt.student_id.is_(None),
                TestAttempt.guest_session_id == guest_session_id,
                TestAttempt.deleted_at.is_(None),
                Test.deleted_at.is_(None),
            )
            .order_by(TestAttempt.started_at.desc())
            .limit(limit)
            .all()
        )
        test_ids = list({attempt.test_id for attempt, _, _ in rows})
        skill_map: dict[UUID, Optional[str]] = {}
        if test_ids:
            sections = (
                db.query(TestSection.test_id, TestSection.skill_area)
                .filter(
                    TestSection.test_id.in_(test_ids),
                    TestSection.deleted_at.is_(None),
                )
                .order_by(TestSection.order_number.asc())
                .all()
            )
            for t_id, s_area in sections:
                if t_id not in skill_map:
                    skill_map[t_id] = self._safe_enum_str(s_area)

        results: list[dict[str, Any]] = []
        for attempt, test_title, time_limit_minutes in rows:
            results.append(
                {
                    "id": attempt.id,
                    "test_id": attempt.test_id,
                    "test_title": test_title,
                    "skill": skill_map.get(attempt.test_id),
                    "status": attempt.status.value if hasattr(attempt.status, "value") else str(attempt.status),
                    "score": float(attempt.total_score) if attempt.total_score is not None else None,
                    "band_score": float(attempt.band_score) if attempt.band_score is not None else None,
                    "started_at": attempt.started_at,
                    "submitted_at": attempt.submitted_at,
                    "time_limit_minutes": self._safe_int(time_limit_minutes),
                    "time_taken_seconds": self._safe_int(attempt.time_taken_seconds),
                }
            )
        return results

    def get_guest_quota_session_summary(
        self,
        db: Session,
        guest_session_id: str,
    ) -> dict[str, Any]:
        """Return guest session attempt summary for /public/quota without consuming quota."""
        attempts_count = (
            db.query(func.count(TestAttempt.id))
            .join(Test, Test.id == TestAttempt.test_id)
            .filter(
                TestAttempt.student_id.is_(None),
                TestAttempt.guest_session_id == guest_session_id,
                TestAttempt.deleted_at.is_(None),
                Test.deleted_at.is_(None),
            )
            .scalar()
            or 0
        )
        recent_attempts = self.list_guest_attempts_history(db, guest_session_id=guest_session_id, limit=20)
        in_progress_attempt = next(
            (item for item in recent_attempts if item["status"] == AttemptStatus.IN_PROGRESS.value),
            None,
        )
        return {
            "attempts_count": int(attempts_count),
            "in_progress_attempt": in_progress_attempt,
            "recent_attempts": recent_attempts,
        }
    
    def _recompute_attempt_scores(self, db: Session, attempt: TestAttempt) -> dict[str, Any]:
        """Recompute total_score, percentage_score, skill_bands, ai_band_score, teacher_band_score across ALL responses."""
        test_questions = (
            db.query(TestQuestion)
            .options(
                joinedload(TestQuestion.question),
                joinedload(TestQuestion.group)
                .joinedload(QuestionGroup.part)
                .joinedload(TestSectionPart.test_section),
            )
            .filter(TestQuestion.test_id == attempt.test_id)
            .all()
        )
        responses_map = {
            r.question_id: r
            for r in db.query(TestResponse).filter(TestResponse.attempt_id == attempt.id).all()
        }

        total_points_earned = 0.0
        max_total_points = 0.0

        obj_earned = {"reading": 0.0, "listening": 0.0}
        obj_max = {"reading": 0.0, "listening": 0.0}

        w_ai: dict[str, Optional[float]] = {"task1": None, "task2": None}
        w_teacher: dict[str, Optional[float]] = {"task1": None, "task2": None}
        sp_ai: list[float] = []
        sp_teacher: list[float] = []
        has_any_teacher_subjective = False

        for tq in test_questions:
            max_pts = float(tq.points or 0.0)
            max_total_points += max_pts
            resp = responses_map.get(tq.question_id)
            qb = tq.question or (resp.question if resp else None)
            q_type = getattr(qb, "question_type", None) if qb else None

            if resp is not None:
                total_points_earned += float(resp.points_earned or 0.0)

            group = getattr(tq, "group", None)
            part = getattr(group, "part", None) if group else None
            section = getattr(part, "test_section", None) if part else None
            sec_skill = self._safe_enum_str(getattr(section, "skill_area", None)) if section else None
            qb_skill = self._safe_enum_str(getattr(qb, "skill_area", None)) if qb else None
            skill = sec_skill or qb_skill

            if q_type is not None and QuestionType.is_auto_gradable(q_type):
                bucket = "listening" if skill == "listening" else "reading"
                obj_max[bucket] += max_pts
                if resp is not None:
                    obj_earned[bucket] += float(resp.points_earned or 0.0)
            elif q_type == QuestionType.WRITING_TASK_1 and resp is not None:
                if resp.ai_band_score is not None:
                    w_ai["task1"] = float(resp.ai_band_score)
                if resp.teacher_band_score is not None:
                    w_teacher["task1"] = float(resp.teacher_band_score)
                    has_any_teacher_subjective = True
            elif q_type == QuestionType.WRITING_TASK_2 and resp is not None:
                if resp.ai_band_score is not None:
                    w_ai["task2"] = float(resp.ai_band_score)
                if resp.teacher_band_score is not None:
                    w_teacher["task2"] = float(resp.teacher_band_score)
                    has_any_teacher_subjective = True
            elif q_type in (
                QuestionType.SPEAKING_PART_1,
                QuestionType.SPEAKING_PART_2,
                QuestionType.SPEAKING_PART_3,
            ) and resp is not None:
                if resp.ai_band_score is not None:
                    sp_ai.append(float(resp.ai_band_score))
                if resp.teacher_band_score is not None:
                    sp_teacher.append(float(resp.teacher_band_score))
                    has_any_teacher_subjective = True

        # Fallback if test_questions wasn't mocked/loaded properly
        if max_total_points == 0.0 and responses_map:
            total_points_earned = sum(float(r.points_earned or 0.0) for r in responses_map.values())

        reading_band = raw_score_to_ielts_band(obj_earned["reading"], obj_max["reading"], "reading") if obj_max["reading"] > 0 else None
        listening_band = raw_score_to_ielts_band(obj_earned["listening"], obj_max["listening"], "listening") if obj_max["listening"] > 0 else None
        writing_ai_band = compute_writing_band(w_ai["task1"], w_ai["task2"])
        writing_teacher_band = compute_writing_band(w_teacher["task1"], w_teacher["task2"])
        speaking_ai_band = round_ielts_band(sum(sp_ai) / len(sp_ai)) if sp_ai else None
        speaking_teacher_band = round_ielts_band(sum(sp_teacher) / len(sp_teacher)) if sp_teacher else None

        skill_bands: dict[str, Optional[float]] = {
            "reading": reading_band,
            "listening": listening_band,
            "writing_ai": writing_ai_band,
            "writing_teacher": writing_teacher_band,
            "speaking_ai": speaking_ai_band,
            "speaking_teacher": speaking_teacher_band,
        }

        ai_components = [b for b in (reading_band, listening_band, writing_ai_band, speaking_ai_band) if b is not None]
        has_subjective_ai = writing_ai_band is not None or speaking_ai_band is not None
        overall_ai_band = round_ielts_band(sum(ai_components) / len(ai_components)) if has_subjective_ai and ai_components else None

        teacher_components = [
            b for b in (reading_band, listening_band, writing_teacher_band, speaking_teacher_band) if b is not None
        ]
        overall_teacher_band = (
            round_ielts_band(sum(teacher_components) / len(teacher_components))
            if has_any_teacher_subjective and teacher_components
            else None
        )

        obj_only_components = [b for b in (reading_band, listening_band) if b is not None]
        effective_band = (
            overall_teacher_band
            if overall_teacher_band is not None
            else (
                overall_ai_band
                if overall_ai_band is not None
                else (round_ielts_band(sum(obj_only_components) / len(obj_only_components)) if obj_only_components else 0.0)
            )
        )

        if max_total_points > 0:
            attempt.total_score = round((total_points_earned / max_total_points) * 10.0, 2)
            attempt.percentage_score = round((total_points_earned / max_total_points) * 100.0, 2)
        else:
            attempt.total_score = 0.0
            attempt.percentage_score = 0.0

        attempt.skill_bands = skill_bands
        if overall_ai_band is not None:
            attempt.ai_band_score = overall_ai_band
        if overall_teacher_band is not None:
            attempt.teacher_band_score = overall_teacher_band

        return {
            "total_points_earned": total_points_earned,
            "max_total_points": max_total_points,
            "skill_bands": skill_bands,
            "ai_band_score": overall_ai_band,
            "teacher_band_score": overall_teacher_band,
            "effective_band": effective_band,
        }

    def get_grading_status(
        self,
        db: Session,
        attempt_id: UUID,
        user_id: UUID,
        user_role: UserRole,
    ) -> AttemptGradingStatusResponse:
        attempt = db.query(TestAttempt).filter(TestAttempt.id == attempt_id, TestAttempt.deleted_at.is_(None)).first()
        if not attempt:
            raise HTTPException(404, "Attempt not found")
        is_staff = user_role in (UserRole.TEACHER, UserRole.TA, UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN)
        if not is_staff:
            if attempt.student_id != user_id:
                raise HTTPException(403, "Not authorized to view grading status")
        elif user_role in (UserRole.TEACHER, UserRole.TA):
            from types import SimpleNamespace
            from app.repositories.test_repository import test_repository
            test_repository.assert_teacher_can_access_attempt(
                db, attempt, SimpleNamespace(id=user_id, role=user_role)
            )
        return AttemptGradingStatusResponse(
            attempt_id=attempt.id,
            status=attempt.status.value if hasattr(attempt.status, "value") else str(attempt.status),
            ai_grading_status=attempt.ai_grading_status.value if hasattr(attempt.ai_grading_status, "value") else str(attempt.ai_grading_status),
            ai_grading_error=attempt.ai_grading_error,
            ai_grading_progress=attempt.ai_grading_progress,
            band_score=float(attempt.band_score) if attempt.band_score is not None else None,
            ai_band_score=float(attempt.ai_band_score) if attempt.ai_band_score is not None else None,
            teacher_band_score=float(attempt.teacher_band_score) if attempt.teacher_band_score is not None else None,
            skill_bands=attempt.skill_bands,
            graded_at=attempt.graded_at,
        )

    async def retry_ai_grading(
        self,
        db: Session,
        attempt_id: UUID,
        user_id: UUID,
        user_role: UserRole,
        background_tasks: Optional[BackgroundTasks] = None,
        force: bool = False,
    ) -> AttemptGradingStatusResponse:
        """Re-queue AI grading for Writing and/or Speaking responses that failed or have no AI score."""
        attempt = (
            db.query(TestAttempt)
            .options(
                joinedload(TestAttempt.test),
                joinedload(TestAttempt.responses).joinedload(TestResponse.question),
            )
            .filter(TestAttempt.id == attempt_id, TestAttempt.deleted_at.is_(None))
            .first()
        )
        if not attempt:
            raise HTTPException(404, "Attempt not found")
        is_staff = user_role in (UserRole.TEACHER, UserRole.TA, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN)
        if not is_staff:
            if attempt.student_id != user_id:
                raise HTTPException(403, "Not authorized to retry AI grading")
        elif user_role in (UserRole.TEACHER, UserRole.TA):
            from types import SimpleNamespace
            from app.repositories.test_repository import test_repository
            test_repository.assert_teacher_can_access_attempt(
                db, attempt, SimpleNamespace(id=user_id, role=user_role)
            )
        if attempt.ai_grading_status in (AIGradingStatus.QUEUED, AIGradingStatus.GRADING):
            return self.get_grading_status(db, attempt_id, user_id, user_role)

        writing_qids: list[UUID] = []
        speaking_file_map: dict[str, str] = {}
        speaking_flags: dict[str, bool] = {}
        speaking_qids: list[UUID] = []

        for resp in attempt.responses or []:
            qb = resp.question
            if not qb:
                continue
            needs_ai = force or resp.ai_band_score is None
            if not needs_ai:
                continue
            if qb.question_type in (QuestionType.WRITING_TASK_1, QuestionType.WRITING_TASK_2):
                if (resp.response_text or "").strip():
                    writing_qids.append(qb.id)
            elif qb.question_type in (
                QuestionType.SPEAKING_PART_1,
                QuestionType.SPEAKING_PART_2,
                QuestionType.SPEAKING_PART_3,
            ):
                f_id = resp.response_data.get("file_upload_id") if isinstance(resp.response_data, dict) else None
                if f_id:
                    speaking_qids.append(qb.id)
                    speaking_file_map[str(qb.id)] = str(f_id)
                    speaking_flags[str(qb.id)] = bool(resp.flagged_for_review)

        total_jobs = len(writing_qids) + len(speaking_qids)
        if total_jobs == 0:
            raise HTTPException(400, "Không có câu hỏi Writing/Speaking nào cần chấm lại bằng AI.")

        is_practice = attempt.test is not None and attempt.test.class_id is None
        attempt.ai_grading_status = AIGradingStatus.QUEUED
        attempt.ai_grading_error = None
        attempt.ai_grading_progress = {
            "total": total_jobs,
            "completed": 0,
            "failed": 0,
            "stage": "queued",
        }
        db.commit()

        from app.services.test.speaking_service import speaking_service
        import asyncio

        def _enqueue(fn, *args):
            if background_tasks is not None:
                background_tasks.add_task(fn, *args)
            else:
                asyncio.create_task(fn(*args))

        owner_id = attempt.student_id or user_id
        if writing_qids:
            _enqueue(self._grade_writing_in_background, attempt.id, writing_qids, owner_id, is_practice)
        if speaking_qids:
            _enqueue(
                speaking_service._grade_speaking_in_background,
                attempt.id,
                speaking_qids,
                speaking_file_map,
                speaking_flags,
                owner_id,
            )

        return AttemptGradingStatusResponse(
            attempt_id=attempt.id,
            status=attempt.status.value if hasattr(attempt.status, "value") else str(attempt.status),
            ai_grading_status=attempt.ai_grading_status.value,
            ai_grading_error=None,
            ai_grading_progress=attempt.ai_grading_progress,
            band_score=float(attempt.band_score) if attempt.band_score is not None else None,
            ai_band_score=float(attempt.ai_band_score) if attempt.ai_band_score is not None else None,
            teacher_band_score=float(attempt.teacher_band_score) if attempt.teacher_band_score is not None else None,
            skill_bands=attempt.skill_bands,
            graded_at=attempt.graded_at,
        )

    async def grade_attempt(
        self,
        db: Session,
        attempt_id: UUID,
        teacher_id: UUID,
        data: GradeAttemptRequest,
        viewer_role: Optional[UserRole] = None,
    ):
        attempt = (
            db.query(TestAttempt)
            .options(joinedload(TestAttempt.test))
            .filter(
                TestAttempt.id == attempt_id,
                TestAttempt.status.in_([AttemptStatus.SUBMITTED, AttemptStatus.GRADED]),
            )
            .first()
        )

        if not attempt:
            raise HTTPException(404, "Attempt not found or not ready for grading")

        if viewer_role is not None:
            from types import SimpleNamespace
            from app.repositories.test_repository import test_repository
            test_repository.assert_teacher_can_access_attempt(
                db, attempt, SimpleNamespace(id=teacher_id, role=viewer_role)
            )

        test_questions = db.query(TestQuestion).filter(
            TestQuestion.test_id == attempt.test_id
        ).all()
        points_map = {tq.question_id: float(tq.points) for tq in test_questions}

        responses_map = {
            resp.question_id: resp
            for resp in db.query(TestResponse)
            .options(joinedload(TestResponse.question))
            .filter(TestResponse.attempt_id == attempt_id)
            .all()
        }

        for item in data.questions:
            resp = responses_map.get(item.question_id)
            if not resp:
                continue

            qb = resp.question
            q_type = getattr(qb, "question_type", None) if qb else None
            is_speaking = q_type in (
                QuestionType.SPEAKING_PART_1,
                QuestionType.SPEAKING_PART_2,
                QuestionType.SPEAKING_PART_3,
            )
            skill_name = "speaking" if is_speaking else "writing"

            norm_teacher_rubric = normalize_rubric_scores(item.teacher_rubric_scores, skill_name)
            teacher_band = item.teacher_band_score
            if teacher_band is None and norm_teacher_rubric:
                keys = (
                    ("fluency_coherence", "lexical_resource", "grammatical_range", "pronunciation")
                    if is_speaking
                    else ("task_response", "coherence_cohesion", "lexical_resource", "grammatical_range")
                )
                vals = [norm_teacher_rubric[k] for k in keys if k in norm_teacher_rubric]
                if vals:
                    teacher_band = round_ielts_band(sum(vals) / len(vals))
            elif teacher_band is not None:
                teacher_band = round_ielts_band(float(teacher_band))

            max_q_points = points_map.get(item.question_id, 0.0)
            teacher_pts = item.teacher_points_earned
            if max_q_points > 0:
                teacher_pts = max(0.0, min(max_q_points, float(teacher_pts)))

            resp.teacher_points_earned = teacher_pts
            resp.teacher_band_score = teacher_band
            resp.teacher_rubric_scores = norm_teacher_rubric
            resp.teacher_feedback = item.teacher_feedback

            # Sync effective columns without ever touching ai_* columns
            resp.points_earned = teacher_pts
            if teacher_band is not None:
                resp.band_score = teacher_band
            if norm_teacher_rubric is not None:
                resp.rubric_scores = norm_teacher_rubric

        # Recompute scores across ALL responses (preserves Reading/Listening points!)
        scores_summary = self._recompute_attempt_scores(db, attempt)
        attempt.band_score = scores_summary.get("effective_band")
        passing_score = float(attempt.test.passing_score or 60.0) if attempt.test else 60.0
        attempt.passed = float(attempt.percentage_score or 0.0) >= passing_score

        attempt.teacher_feedback = data.overall_feedback
        attempt.graded_by = teacher_id
        attempt.graded_at = datetime.now(timezone.utc)
        attempt.status = AttemptStatus.GRADED

        audit_service.log(
            db=db,
            user_id=teacher_id,
            action=AuditAction.GRADE,
            table_name="test_attempts",
            record_id=attempt.id,
            new_values={
                "attempt_id": str(attempt.id),
                "graded_by": str(teacher_id),
                "total_score": float(attempt.total_score or 0),
                "percentage_score": float(attempt.percentage_score or 0),
                "band_score": float(attempt.band_score or 0),
                "ai_band_score": float(attempt.ai_band_score) if attempt.ai_band_score is not None else None,
                "teacher_band_score": float(attempt.teacher_band_score) if attempt.teacher_band_score is not None else None,
            }
        )

        db.commit()
        db.refresh(attempt)

        await recommendation_service.invalidate_student_recommendation_cache(db, attempt.student_id)

        if attempt.student_id:
            noti = NotificationCreate(
                user_id=attempt.student_id,
                title="Kết quả bài kiểm tra đã có",
                content=(
                    f"Bài kiểm tra của bạn đã được chấm. "
                    f"Band score: {attempt.band_score}, "
                    f"{'Đạt' if attempt.passed else 'Chưa đạt'}."
                ),
                notification_type=NotificationType.GRADE_AVAILABLE,
                priority=NotificationPriority.NORMAL,
                action_url=f"/student/tests/results/{attempt.id}",
            )

            await notification_service.send_notification(
                db=db,
                noti_info=noti
            )

        attempt = db.query(TestAttempt).options(
            joinedload(TestAttempt.test),
            joinedload(TestAttempt.responses).joinedload(TestResponse.question)
        ).filter(TestAttempt.id == attempt_id).first()

        return self._build_full_attempt_response(db=db, attempt=attempt, is_teacher_view=True)



    # ============================================================
    # 5. HELPER METHODS
    # ============================================================
    def _check_answer_correctness(
        self,
        user_answer: Any,
        correct_answer: str,
        question_type: QuestionType
    ) -> bool:
        """
        Check if user answer is correct using the appropriate grading strategy
        """
        # 1. Lấy bộ chấm điểm tương ứng với loại câu hỏi
        grader = get_grader(question_type)
        # 2. Thực hiện chấm điểm
        return grader.check(user_answer, correct_answer)

    def _calculate_band_score(self, percentage: float, skill: str = "listening") -> float:
        """Convert score ratio to IELTS band score (0-9, step 0.5) using Cambridge 40-question lookup table."""
        return raw_score_to_ielts_band(percentage, 100.0, skill=skill)
    
    def finalize_score(self, attempt, total_points_earned, max_total_points, any_manual_grading_required):
        # Calculate percentage and scale total_score to max = 10
        if max_total_points > 0:
            attempt.total_score = round((total_points_earned / max_total_points) * 10, 2)
            attempt.percentage_score = round((total_points_earned / max_total_points) * 100, 2)
        else:
            attempt.total_score = 0.0
            attempt.percentage_score = 0.0
            
        # Determine Status & Band Score
        if any_manual_grading_required:
            attempt.status = AttemptStatus.SUBMITTED # Chờ Teacher chấm tiếp
            attempt.band_score = None # Chưa có band cuối cùng
            attempt.passed = None
        else:
            # Fully auto-graded
            attempt.status = AttemptStatus.GRADED
            attempt.passed = attempt.percentage_score >= float(attempt.test.passing_score)
            # Calculate band score if applicable (Simulation)
            attempt.band_score = self._calculate_band_score(attempt.percentage_score)

        graded_by = attempt.graded_by if isinstance(attempt.graded_by, UUID) else None
        ai_feedback = attempt.ai_feedback if isinstance(attempt.ai_feedback, dict) else None
        teacher_feedback = attempt.teacher_feedback if isinstance(attempt.teacher_feedback, str) else None
        return ai_feedback,graded_by,teacher_feedback
    
    @staticmethod
    def _safe_enum_str(val: Any) -> Optional[str]:
        if val is None:
            return None
        enum_val = getattr(val, 'value', None)
        if isinstance(enum_val, str):
            return enum_val
        if isinstance(val, str):
            return val
        return None

    @staticmethod
    def _safe_str(val: Any) -> Optional[str]:
        return val if isinstance(val, str) else None

    @staticmethod
    def _safe_int(val: Any) -> Optional[int]:
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        return None

    @staticmethod
    def _safe_float(val: Any) -> Optional[float]:
        if isinstance(val, (int, float, Decimal)) and not isinstance(val, bool):
            return float(val)
        return None

    @staticmethod
    def _infer_skill_from_qtype(q_type_str: Optional[str]) -> Optional[str]:
        if not q_type_str:
            return None
        if q_type_str.startswith("writing_"):
            return "writing"
        if q_type_str.startswith("speaking_"):
            return "speaking"
        return None

    _FREEMIUM_MASKED_RESPONSE_KEYS = (
        "corrections",
        "language_upgrades",
        "upgraded_version",
        "better_version",
        "short_feedback",
        "image_description",
        "pronunciation_breakdown",
        "speech_metrics",
        "refined_transcript",
        "expected_ipa",
        "actual_ipa",
    )

    def _map_response_to_result_schema(
        self,
        resp: TestResponse,
        max_points: float,
        tq: Optional[TestQuestion] = None,
        can_reveal_answers: bool = False,
        mask_freemium_details: bool = False,
    ) -> QuestionResultResponse:
        """Hàm chuẩn hóa 1 dòng dữ liệu DB thành 1 Model Pydantic"""
        qb = resp.question if hasattr(resp, 'question') and resp.question else None
        q_text = self._safe_str(getattr(qb, 'question_text', None)) if qb else None
        q_type = getattr(qb, 'question_type', None) if qb else None
        q_type_str = self._safe_enum_str(q_type) or (str(q_type) if q_type is not None else "")

        group = getattr(tq, 'group', None) if tq is not None else None
        part = getattr(group, 'part', None) if group is not None else None
        section = getattr(part, 'test_section', None) if part is not None else None
        passage = getattr(part, 'passage', None) if part is not None else None

        section_skill = self._safe_enum_str(getattr(section, 'skill_area', None)) if section else None
        qb_skill = self._safe_enum_str(getattr(qb, 'skill_area', None)) if qb else None
        resolved_skill = section_skill or qb_skill or self._infer_skill_from_qtype(q_type_str)

        raw_options = getattr(qb, 'options', None) if qb else None
        safe_options = raw_options if isinstance(raw_options, (list, dict)) else None

        safe_correct_answer: Optional[str] = None
        safe_explanation: Optional[str] = None
        safe_structured_explanation: Optional[DetailedQuestionExplanationResponse] = None
        if can_reveal_answers and qb is not None:
            raw_correct = getattr(qb, 'correct_answer', None)
            if isinstance(raw_correct, str):
                safe_correct_answer = raw_correct
            raw_expl = getattr(qb, 'explanation', None)
            if isinstance(raw_expl, str):
                safe_explanation = raw_expl
            safe_structured_explanation = self._extract_structured_explanation(qb, resp)
        elif can_reveal_answers:
            safe_structured_explanation = self._extract_structured_explanation(None, resp)

        image_url = (
            (self._safe_str(getattr(qb, 'image_url', None)) if qb else None)
            or (self._safe_str(getattr(group, 'image_url', None)) if group else None)
            or (self._safe_str(getattr(part, 'image_url', None)) if part else None)
            or (self._safe_str(getattr(passage, 'image_url', None)) if passage else None)
        )
        audio_url = (
            (self._safe_str(getattr(qb, 'audio_url', None)) if qb else None)
            or (self._safe_str(getattr(part, 'audio_url', None)) if part else None)
        )
        passage_audio_url = self._safe_str(getattr(passage, 'audio_url', None)) if passage else None

        safe_response_data = resp.response_data
        safe_ai_feedback = resp.ai_feedback
        if mask_freemium_details and resolved_skill in ("writing", "speaking"):
            safe_ai_feedback = None
            if isinstance(resp.response_data, dict):
                cleaned_data = {
                    k: v
                    for k, v in resp.response_data.items()
                    if k not in self._FREEMIUM_MASKED_RESPONSE_KEYS
                }
                cleaned_data["freemium_locked"] = True
                safe_response_data = cleaned_data
            else:
                safe_response_data = {"freemium_locked": True}

        return QuestionResultResponse(
            question_id=resp.question_id,
            question_text=q_text,
            question_type=q_type_str,
            order_number=self._safe_int(getattr(tq, 'order_number', None)) if tq else None,
            skill_area=resolved_skill,
            section_name=self._safe_str(getattr(section, 'name', None)) if section else None,
            part_name=self._safe_str(getattr(part, 'name', None)) if part else None,
            part_order=self._safe_int(getattr(part, 'order_number', None)) if part else None,
            group_name=self._safe_str(getattr(group, 'name', None)) if group else None,
            group_instructions=self._safe_str(getattr(group, 'instructions', None)) if group else None,
            options=safe_options,
            correct_answer=safe_correct_answer,
            explanation=safe_explanation,
            structured_explanation=safe_structured_explanation,
            image_url=image_url,
            audio_url=audio_url,
            passage_title=self._safe_str(getattr(passage, 'title', None)) if passage else None,
            passage_content=self._safe_str(getattr(passage, 'text_content', None)) if passage else None,
            passage_audio_url=passage_audio_url,

            user_answer=resp.response_text,
            response_data=safe_response_data,
            audio_response_url=resp.audio_response_url,
            is_correct=resp.is_correct,
            auto_graded=resp.auto_graded,
            
            points_earned=float(resp.points_earned or 0),
            max_points=float(max_points or 0),
            band_score=float(resp.teacher_band_score) if resp.teacher_band_score else (float(resp.ai_band_score) if resp.ai_band_score else None),
            rubric_scores=resp.teacher_rubric_scores if resp.teacher_rubric_scores else resp.ai_rubric_scores,
            
            ai_points_earned=float(resp.ai_points_earned) if resp.ai_points_earned is not None else None,
            ai_band_score=float(resp.ai_band_score) if resp.ai_band_score is not None else None,
            ai_rubric_scores=resp.ai_rubric_scores,
            ai_feedback=safe_ai_feedback,
            
            teacher_points_earned=float(resp.teacher_points_earned) if resp.teacher_points_earned is not None else None,
            teacher_band_score=float(resp.teacher_band_score) if resp.teacher_band_score is not None else None,
            teacher_rubric_scores=resp.teacher_rubric_scores,
            teacher_feedback=resp.teacher_feedback,
            
            time_spent_seconds=resp.time_spent_seconds,
            flagged_for_review=resp.flagged_for_review
        )

    def _build_full_attempt_response(
        self,
        db: Session,
        attempt: TestAttempt,
        is_teacher_view: bool = False,
        mask_freemium_details: bool = False,
    ) -> TestAttemptDetailResponse:
        """Hàm duy nhất để build toàn bộ Response cho API Get Detail (O(1) memory lookup)"""
        # Get student user details
        student_name = "N/A"
        if attempt.student_id:
            user = db.query(User).filter(User.id == attempt.student_id).first()
            if user:
                first = getattr(user, 'first_name', '') or ''
                last = getattr(user, 'last_name', '') or ''
                student_name = f"{first} {last}".strip() or "N/A"

        # 1. Lấy bản đồ câu hỏi kèm hierarchy context (Section -> Part -> Passage / Group)
        test_questions = (
            db.query(TestQuestion)
            .options(
                joinedload(TestQuestion.group)
                .joinedload(QuestionGroup.part)
                .joinedload(TestSectionPart.test_section),
                joinedload(TestQuestion.group)
                .joinedload(QuestionGroup.part)
                .joinedload(TestSectionPart.passage),
            )
            .filter(TestQuestion.test_id == attempt.test_id)
            .all()
        )
        tq_map = {tq.question_id: tq for tq in test_questions}
        points_map = {tq.question_id: float(tq.points) for tq in test_questions}

        # Determine whether answers/explanations can be revealed
        test_obj = attempt.test if hasattr(attempt, 'test') and attempt.test else None
        raw_show_results = getattr(test_obj, 'show_results_immediately', None) if test_obj else None
        show_results_immediately = raw_show_results if isinstance(raw_show_results, bool) else None

        can_reveal_answers = False
        if is_teacher_view:
            can_reveal_answers = True
        elif attempt.status == AttemptStatus.GRADED:
            can_reveal_answers = True
        elif attempt.status == AttemptStatus.SUBMITTED and show_results_immediately is not False:
            can_reveal_answers = True

        # 2. Sort responses by TestQuestion.order_number so questions follow exam sequence
        def _sort_key(resp: TestResponse) -> int:
            tq = tq_map.get(resp.question_id)
            order = self._safe_int(getattr(tq, 'order_number', None)) if tq else None
            return order if order is not None else 10**9

        sorted_responses = sorted(list(attempt.responses or []), key=_sort_key)

        details_list = [
            self._map_response_to_result_schema(
                resp=resp,
                max_points=points_map.get(resp.question_id, 0.0),
                tq=tq_map.get(resp.question_id),
                can_reveal_answers=can_reveal_answers,
                mask_freemium_details=mask_freemium_details,
            )
            for resp in sorted_responses
        ]

        skills: list[str] = []
        for item in details_list:
            if item.skill_area and item.skill_area not in skills:
                skills.append(item.skill_area)
        primary_skill: Optional[str] = (
            skills[0] if len(skills) == 1 else ("mixed" if len(skills) > 1 else None)
        )

        raw_graded_at = getattr(attempt, 'graded_at', None)
        safe_graded_at = raw_graded_at if isinstance(raw_graded_at, datetime) else None

        return TestAttemptDetailResponse(
            id=attempt.id,
            test_id=attempt.test_id,
            test_title=self._safe_str(getattr(test_obj, 'title', None)) if test_obj else None,
            test_type=self._safe_enum_str(getattr(test_obj, 'test_type', None)) if test_obj else None,
            passing_score=self._safe_float(getattr(test_obj, 'passing_score', None)) if test_obj else None,
            show_results_immediately=show_results_immediately,
            primary_skill=primary_skill,
            skills=skills,
            student_id=attempt.student_id,
            student_name=student_name,
            attempt_number=attempt.attempt_number, 
            started_at=attempt.started_at, 
            submitted_at=attempt.submitted_at,
            time_taken_seconds=attempt.time_taken_seconds,
            
            total_score=float(attempt.total_score or 0),
            percentage_score=float(attempt.percentage_score or 0),
            band_score=float(attempt.band_score) if attempt.band_score is not None else None,
            ai_band_score=float(attempt.ai_band_score) if getattr(attempt, 'ai_band_score', None) is not None else None,
            teacher_band_score=float(attempt.teacher_band_score) if getattr(attempt, 'teacher_band_score', None) is not None else None,
            skill_bands=attempt.skill_bands if isinstance(getattr(attempt, 'skill_bands', None), dict) else None,
            passed=attempt.passed,
            status=attempt.status.value if attempt.status else None,
            ai_grading_status=(
                attempt.ai_grading_status.value
                if hasattr(getattr(attempt, 'ai_grading_status', None), 'value')
                else str(getattr(attempt, 'ai_grading_status', None) or "none")
            ),
            ai_grading_error=getattr(attempt, 'ai_grading_error', None),
            ai_grading_progress=attempt.ai_grading_progress if isinstance(getattr(attempt, 'ai_grading_progress', None), dict) else None,
            
            ai_feedback=(
                {"freemium_locked": True}
                if mask_freemium_details and attempt.ai_feedback
                else attempt.ai_feedback
            ),
            teacher_feedback=attempt.teacher_feedback,
            graded_by=attempt.graded_by,
            graded_at=safe_graded_at,
            ip_address=str(attempt.ip_address) if attempt.ip_address else None,
            user_agent=attempt.user_agent,
            
            details=details_list
        )


attempt_service = AttemptService()