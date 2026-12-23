# app/services/test/test_attempt_service.py

from decimal import Decimal
import math

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload
from fastapi import HTTPException, UploadFile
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
    AttemptStatus, QuestionType, TestStatus
)
from app.schemas.base_schema import PaginationMetadata, PaginationResponse
from app.schemas.base_schema import PaginationResponse
from app.services.test.ai_grade import ai_grade_service
from app.schemas.test.test_attempt import (
    StartAttemptResponse,
    SubmitAttemptRequest,
    SubmitAttemptResponse,
    GuestSubmitAttemptResponse,
    QuestionResult,
    GradeAttemptRequest,
    TestAttemptSummaryResponse,
    TestAttemptHistoryResponse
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
from app.services.test.test_grader_service import get_grader
from app.services.ai.recommendation_service import recommendation_service
from app.core.redis import redis_manager
from app.core.rate_limit import ai_grader_user_limiter, guest_ai_grader_ip_limiter

class AttemptService:
    
    # ============================================================
    # 1. START ATTEMPT
    # ============================================================
    def start_attempt(self, db: Session, test_id: UUID, student_id: UUID) -> StartAttemptResponse:
        # Load test
        test: Test = db.query(Test).filter(Test.id == test_id, Test.deleted_at.is_(None)).first()
        if not test:
            raise HTTPException(status_code=404, detail="Test not found")

        # Check start/end time
        now = datetime.now(timezone.utc)
        if test.start_time and now < test.start_time:
            raise HTTPException(status_code=400, detail="Test not started yet")
        if test.end_time and now > test.end_time:
            raise HTTPException(status_code=400, detail="Test has ended")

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
        test = (
            db.query(Test)
            .filter(
                Test.id == test_id,
                Test.deleted_at.is_(None),
                Test.status == TestStatus.PUBLISHED,
                Test.class_id.is_(None),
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
        user_id: UUID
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
        
        # 2. Prepare Data
        # Fetch all questions in this test to get max_points and type
        # Join TestQuestion to get overridden points
        questions_query = (
            db.query(QuestionBank, TestQuestion.points)
            .join(TestQuestion, TestQuestion.question_id == QuestionBank.id)
            .filter(TestQuestion.test_id == attempt.test_id)
            .all()
        )
        
        # Map: question_id -> (QuestionObj, max_points)
        q_map = {q.id: (q, float(pts)) for q, pts in questions_query}
        
        # Map: user submission dict
        answers_map = {item.question_id: item for item in data.responses}

        import asyncio

        total_points_earned = 0.0
        max_total_points = 0.0

        is_practice_test = (
            attempt.test is not None and attempt.test.class_id is None
        )
        any_manual_grading_required = False
        question_results = []
        prepared_items = []
        writing_ai_jobs = []

        # 3. Process Each Question
        for q_id, (qb, max_points) in q_map.items():
            submission = answers_map.get(q_id)

            # Check if response exists (e.g. from Speaking submission)
            existing_resp = db.query(TestResponse).filter(
                TestResponse.attempt_id == attempt.id,
                TestResponse.question_id == q_id
            ).first()

            # --- Default Values ---
            points_earned = 0.0
            is_correct = None
            auto_graded = False

            ai_points_earned = None
            ai_band_score = None
            ai_rubric_scores = None
            ai_feedback = None

            flagged = submission.flagged_for_review if submission else False
            student_data = submission.response_data if submission else None

            # Extract text answer if applicable (for AI grading/Feedback)
            student_text = submission.response_text if submission else ""

            # --- A. AUTO GRADING (Reading / Listening) ---
            if QuestionType.is_auto_gradable(qb.question_type):
                auto_graded = True
                if submission and qb.correct_answer:
                    # Normalize submission structure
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

            # --- B. MANUAL / AI GRADING (Writing) ---
            elif qb.question_type in [QuestionType.WRITING_TASK_1, QuestionType.WRITING_TASK_2]:
                if is_practice_test:
                    auto_graded = True
                else:
                    auto_graded = False
                    any_manual_grading_required = True
                max_total_points += max_points # Vẫn cộng vào tổng điểm tối đa

                if submission and student_text.strip():
                    task_type = 2 if qb.question_type == QuestionType.WRITING_TASK_2 else 1
                    writing_ai_jobs.append((len(prepared_items), qb, task_type, student_text))

            # --- C. SPEAKING (Should be handled in separate API, but handle fallback) ---
            elif qb.question_type in [
                QuestionType.SPEAKING_PART_1,
                QuestionType.SPEAKING_PART_2,
                QuestionType.SPEAKING_PART_3
            ]:
                if is_practice_test:
                    auto_graded = True
                    if existing_resp and existing_resp.ai_points_earned is not None:
                        points_earned = float(existing_resp.ai_points_earned)
                        total_points_earned += points_earned
                else:
                    auto_graded = False
                    any_manual_grading_required = True
                max_total_points += max_points
                # Speaking responses are usually submitted via submit_speaking endpoint
                # If they exist here, it might be just text notes or placeholders

            prepared_items.append({
                "q_id": q_id,
                "max_points": max_points,
                "submission": submission,
                "existing_resp": existing_resp,
                "points_earned": points_earned,
                "is_correct": is_correct,
                "auto_graded": auto_graded,
                "ai_points_earned": ai_points_earned,
                "ai_band_score": ai_band_score,
                "ai_rubric_scores": ai_rubric_scores,
                "ai_feedback": ai_feedback,
                "flagged": flagged,
                "student_data": student_data,
                "student_text": student_text,
            })

        # 3b. Enforce AI Grader quota & execute Writing AI grading tasks
        if writing_ai_jobs:
            raw_role = db.query(User.role).filter(User.id == user_id).scalar()
            user_role = raw_role if isinstance(raw_role, (UserRole, str)) else None
            await ai_grader_user_limiter.check_and_consume(user_id, user_role)

            grading_tasks = [
                ai_grade_service.ai_grade_writing(
                    question=qb,
                    task_type=task_type,
                    answer=text_ans,
                )
                for _, qb, task_type, text_ans in writing_ai_jobs
            ]
            ai_results = await asyncio.gather(*grading_tasks, return_exceptions=True)
            if all(isinstance(r, Exception) for r in ai_results):
                await ai_grader_user_limiter.rollback(user_id)

            for (item_idx, qb, _, text_ans), ai_result in zip(writing_ai_jobs, ai_results):
                item = prepared_items[item_idx]
                if isinstance(ai_result, Exception):
                    print(f"AI Grading Error for Q {qb.id}: {ai_result}")
                    # Không fail request, chỉ log lỗi, để teacher chấm tay hoàn toàn
                    continue

                raw = ai_result.get("raw", {})
                ai_band_score = float(raw.get("overallScore", 0))
                criteria = raw.get("criteriaScores", {}) or raw.get("rubricScores", {}) or {}
                val_tr = float(criteria.get("taskResponse") or criteria.get("task_response") or 0.0)
                val_cc = float(criteria.get("coherenceCohesion") or criteria.get("coherence_cohesion") or 0.0)
                val_lr = float(criteria.get("lexicalResource") or criteria.get("lexical_resource") or 0.0)
                val_gr = float(criteria.get("grammaticalRange") or criteria.get("grammatical_range") or 0.0)
                item["ai_band_score"] = ai_band_score
                item["ai_rubric_scores"] = {
                    "task_response": val_tr,
                    "taskResponse": val_tr,
                    "coherence_cohesion": val_cc,
                    "coherenceCohesion": val_cc,
                    "lexical_resource": val_lr,
                    "lexicalResource": val_lr,
                    "grammatical_range": val_gr,
                    "grammaticalRange": val_gr,
                }
                item["ai_feedback"] = raw.get("detailedFeedback")
                if ai_band_score > 0:
                    item["ai_points_earned"] = round((ai_band_score / 9.0) * item["max_points"], 2)
                if is_practice_test:
                    # Đề tự luyện ngoài thư viện: AI tự chốt điểm luôn, không đưa vào hàng đợi GV
                    item["points_earned"] = float(item["ai_points_earned"] or 0.0)
                    total_points_earned += item["points_earned"]
                else:
                    # Bài giao lớp: tạm để 0 chờ Teacher duyệt
                    item["points_earned"] = 0

                merged_data: dict[str, Any] = dict(item["student_data"]) if isinstance(item["student_data"], dict) else {}
                merged_data["word_count"] = len(text_ans.split())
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
                item["student_data"] = merged_data

        # 4. Save Response to DB & build Result List
        for item in prepared_items:
            if item["existing_resp"]:
                # Update logic if needed, usually we overwrite or skip
                pass
            else:
                new_resp = TestResponse(
                    attempt_id=attempt.id,
                    question_id=item["q_id"],
                    response_text=item["student_text"],
                    response_data=item["student_data"],
                    # Auto grade fields
                    is_correct=item["is_correct"],
                    points_earned=item["points_earned"],
                    auto_graded=item["auto_graded"],
                    # AI fields (Suggestions)
                    ai_points_earned=item["ai_points_earned"],
                    ai_band_score=item["ai_band_score"],
                    ai_rubric_scores=item["ai_rubric_scores"],
                    ai_feedback=item["ai_feedback"],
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
                    # AI info
                    ai_points_earned=item["ai_points_earned"],
                    ai_band_score=item["ai_band_score"],
                    ai_rubric_scores=item["ai_rubric_scores"],
                    ai_feedback=item["ai_feedback"],
                )
            )

        # 6. Finalize Attempt Status & Score
        ai_feedback, graded_by, teacher_feedback = self.finalize_score(attempt, total_points_earned, max_total_points, any_manual_grading_required)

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
                "total_score": float(attempt.total_score or 0),
                "percentage_score": float(attempt.percentage_score or 0)
            }
        )

        db.commit()
        db.refresh(attempt)

        await recommendation_service.invalidate_student_recommendation_cache(db, user_id)

        return SubmitAttemptResponse(
            attempt_id=attempt.id,
            submitted_at=attempt.submitted_at,
            time_taken_seconds=int((attempt.submitted_at - attempt.started_at).total_seconds()),
            
            status=attempt.status.value,
            total_score=float(attempt.total_score or 0),
            percentage_score=float(attempt.percentage_score or 0),
            band_score=float(attempt.band_score) if attempt.band_score else None,
            passed=attempt.passed,
            
            graded_at=attempt.graded_at,
            graded_by=graded_by,
            
            # Feedback (Teacher feedback will be null initially)
            ai_feedback=ai_feedback, 
            teacher_feedback=teacher_feedback,
            
            question_results=question_results
        )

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
                        resp.ai_feedback = json.dumps({"error": str(result)})
                        any_manual_grading_required = True
                    else:
                        resp.ai_feedback = json.dumps(result)
                        resp.auto_graded = True
                        # Parse score and rubric from AI
                        raw_data = result.get("raw", {})
                        if "overallScore" in raw_data:
                            band = float(raw_data["overallScore"])
                            resp.ai_band_score = band
                            resp.ai_points_earned = round((band / 9.0) * max_pts, 2)
                            resp.points_earned = resp.ai_points_earned
                            total_points_earned += resp.points_earned

                        criteria = raw_data.get("criteriaScores") or raw_data.get("rubricScores") or {}
                        if isinstance(criteria, dict) and criteria:
                            val_tr = float(criteria.get("taskResponse") or criteria.get("task_response") or 0.0)
                            val_cc = float(criteria.get("coherenceCohesion") or criteria.get("coherence_cohesion") or 0.0)
                            val_lr = float(criteria.get("lexicalResource") or criteria.get("lexical_resource") or 0.0)
                            val_gr = float(criteria.get("grammaticalRange") or criteria.get("grammatical_range") or 0.0)
                            resp.ai_rubric_scores = {
                                "task_response": val_tr,
                                "taskResponse": val_tr,
                                "coherence_cohesion": val_cc,
                                "coherenceCohesion": val_cc,
                                "lexical_resource": val_lr,
                                "lexicalResource": val_lr,
                                "grammatical_range": val_gr,
                                "grammaticalRange": val_gr,
                            }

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
        attempt_id: UUID
    ):
        attempt = db.query(TestAttempt).options(
            joinedload(TestAttempt.test),
            joinedload(TestAttempt.responses).joinedload(TestResponse.question)
        ).filter(TestAttempt.id == attempt_id).first()

        if not attempt:
            raise HTTPException(404, "Attempt not found")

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
    
    async def grade_attempt(
        self,
        db: Session,
        attempt_id: UUID,
        teacher_id: UUID,
        data: GradeAttemptRequest
    ):
        attempt = (
            db.query(TestAttempt)
            .filter(
                TestAttempt.id == attempt_id,
                TestAttempt.status == AttemptStatus.SUBMITTED
            )
            .first()
        )

        if not attempt:
            raise HTTPException(404, "Attempt not found or not ready for grading")

        total_points = 0
        max_points = 0

        # Fetch all TestQuestion records once
        test_questions = db.query(TestQuestion).filter(
            TestQuestion.test_id == attempt.test_id
        ).all()
        points_map = {tq.question_id: float(tq.points) for tq in test_questions}
        
        # Fetch all responses once
        responses_map = {
            resp.question_id: resp 
            for resp in db.query(TestResponse).filter(
            TestResponse.attempt_id == attempt_id
            ).all()
        }
        
        for item in data.questions:
            resp = responses_map.get(item.question_id)
            if not resp:
                continue

            max_q_points = points_map.get(item.question_id, 0)
            max_points += max_q_points

            resp.teacher_points_earned = item.teacher_points_earned
            resp.teacher_band_score = item.teacher_band_score
            resp.teacher_rubric_scores = item.teacher_rubric_scores
            resp.teacher_feedback = item.teacher_feedback

            resp.points_earned = item.teacher_points_earned
            total_points += item.teacher_points_earned
        
        self.finalize_score(attempt, total_points, max_points, False)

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
                "band_score": float(attempt.band_score or 0)
            }
        )
        
        db.commit()
        db.refresh(attempt)

        await recommendation_service.invalidate_student_recommendation_cache(db, attempt.student_id)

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

        # Reload attempt with relationships for proper response
        attempt = db.query(TestAttempt).options(
            joinedload(TestAttempt.test),
            joinedload(TestAttempt.responses).joinedload(TestResponse.question)
        ).filter(TestAttempt.id == attempt_id).first()

        return self._build_full_attempt_response(db=db, attempt=attempt)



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

    def _calculate_band_score(self, percentage: float) -> float:
        """
        Convert percentage to IELTS band score (0-9, step 0.5)
        Rough conversion for reading/listening simulation
        """
        if percentage < 0:
            return 0.0
        if percentage >= 100:
            return 9.0
        
        # Simple linear conversion table simulation
        # 0-9 scale mapping
        score = (percentage / 100) * 9
        
        # Round to nearest 0.5
        band = round(score * 2) / 2
        return band
    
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
            band_score=float(attempt.band_score) if attempt.band_score else None,
            passed=attempt.passed,
            status=attempt.status.value if attempt.status else None,
            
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