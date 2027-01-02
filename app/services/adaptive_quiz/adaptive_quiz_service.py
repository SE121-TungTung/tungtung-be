"""Service layer for Adaptive Quiz (CAT) sessions and test administration."""

import random
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import settings
from app.core.exceptions import APIException
from app.core.rate_limit import ADAPTIVE_QUIZ_DAILY_LIMIT_BY_ROLE
from app.models.academic import ClassEnrollment, EnrollmentStatus
from app.models.adaptive_quiz import (
    AdaptiveQuizResponse,
    AdaptiveQuizSession,
    AdaptiveSessionPurpose,
    AdaptiveSessionStatus,
)
from app.models.test import QuestionBank
from app.models.user import User, UserRole
from app.repositories.adaptive_quiz_repository import (
    AdaptiveQuestionPoolRepository,
    AdaptiveQuizResponseRepository,
    AdaptiveQuizSessionRepository,
)
from app.services.adaptive_quiz.cat_engine import (
    PLACEMENT_BLUEPRINT,
    VALID_SESSION_SKILLS,
    VALID_SINGLE_SKILLS,
    choose_skill_by_blueprint,
    estimate_skill_breakdown,
    extract_passage_key,
    fisher_information,
    is_stopping_condition_met,
    select_next_question,
    theta_to_band,
    update_theta,
)

STAFF_ROLES = {
    UserRole.SYSTEM_ADMIN,
    UserRole.CENTER_ADMIN,
    UserRole.OFFICE_ADMIN,
    UserRole.TEACHER,
    UserRole.TA,
}

VALID_PURPOSES = {p.value for p in AdaptiveSessionPurpose}


def _skill_str(val: Any) -> str:
    return str(val.value if hasattr(val, "value") else (val or "")).strip().lower()


def _is_placement_assigned(user: User) -> bool:
    prefs = getattr(user, "preferences", None)
    if not isinstance(prefs, dict):
        return False
    return bool(prefs.get("placement_test_assigned") or prefs.get("require_placement_test"))


class AdaptiveQuizService:
    def __init__(self, rng: Optional[random.Random] = None):
        self.session_repo = AdaptiveQuizSessionRepository()
        self.response_repo = AdaptiveQuizResponseRepository()
        self.pool_repo = AdaptiveQuestionPoolRepository()
        self._rng = rng

    def _has_active_enrollment(self, db: Session, user_id: UUID) -> bool:
        row = (
            db.query(ClassEnrollment.id)
            .filter(
                ClassEnrollment.student_id == user_id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
                ClassEnrollment.deleted_at.is_(None),
            )
            .first()
        )
        return row is not None

    def start_session(
        self,
        db: Session,
        current_user: User,
        skill_area: str,
        max_items: int = 20,
        purpose: str = AdaptiveSessionPurpose.PRACTICE.value,
        assignment_id: Optional[UUID] = None,
        bypass_daily_limit: bool = False,
    ) -> AdaptiveQuizSession:
        normalized_purpose = (purpose or AdaptiveSessionPurpose.PRACTICE.value).strip().lower()
        if normalized_purpose not in VALID_PURPOSES:
            raise APIException(
                status_code=400,
                code="INVALID_SESSION_PURPOSE",
                message="Mục đích phiên kiểm tra không hợp lệ",
            )

        if normalized_purpose == AdaptiveSessionPurpose.PLACEMENT.value:
            normalized_skill = "mixed"
            blueprint: Optional[Dict[str, float]] = dict(PLACEMENT_BLUEPRINT)
        else:
            normalized_skill = skill_area.lower().strip()
            if normalized_skill not in VALID_SESSION_SKILLS:
                raise APIException(
                    status_code=400,
                    code="INVALID_SKILL_AREA",
                    message="Kỹ năng hỗ trợ: reading, listening, grammar, vocabulary hoặc mixed",
                )
            blueprint = dict(PLACEMENT_BLUEPRINT) if normalized_skill == "mixed" else None

        # Server-side placement eligibility & 30-day cooldown
        if normalized_purpose == AdaptiveSessionPurpose.PLACEMENT.value:
            assigned = _is_placement_assigned(current_user)
            if not assigned and self._has_active_enrollment(db, current_user.id):
                raise APIException(
                    status_code=403,
                    code="PLACEMENT_NOT_ELIGIBLE",
                    message=(
                        "Bài kiểm tra xếp lớp chỉ dành cho học viên mới chưa có lớp "
                        "hoặc được Quản trị viên chỉ định kiểm tra lại."
                    ),
                )
            # Idempotency: resume in-progress placement session if exists
            active_placement = self.session_repo.get_active_session(
                db,
                current_user.id,
                normalized_skill,
                purpose=AdaptiveSessionPurpose.PLACEMENT.value,
            )
            if active_placement:
                return active_placement

            recent_count = self.session_repo.count_recent_placement_tests(
                db, current_user.id, days=30
            )
            if not assigned and isinstance(recent_count, int) and recent_count > 0:
                raise APIException(
                    status_code=429,
                    code="PLACEMENT_COOLDOWN",
                    message=(
                        "Bạn đã hoàn thành bài kiểm tra xếp lớp trong vòng 30 ngày qua. "
                        "Vui lòng đợi hết thời gian chờ hoặc liên hệ Học vụ nếu cần làm lại."
                    ),
                )

        # Idempotency for assigned sessions
        if assignment_id is not None:
            existing_assigned = self.session_repo.get_active_session_by_assignment(
                db, current_user.id, assignment_id
            )
            if existing_assigned:
                return existing_assigned

        # Idempotency for practice / checkpoint sessions (checked before daily limit so in-progress sessions can resume)
        if normalized_purpose != AdaptiveSessionPurpose.PLACEMENT.value and assignment_id is None:
            active_session = self.session_repo.get_active_session(
                db, current_user.id, normalized_skill, purpose=normalized_purpose
            )
            if active_session:
                return active_session

        # Daily adaptive quiz session limit (bypassed for teacher-assigned progress checks)
        is_assigned_check = (
            bypass_daily_limit
            or normalized_purpose == AdaptiveSessionPurpose.PROGRESS_CHECK.value
        )
        if not is_assigned_check:
            role_key = current_user.role
            if not isinstance(role_key, UserRole):
                try:
                    role_key = UserRole(str(role_key))
                except ValueError:
                    role_key = None
            daily_limit = ADAPTIVE_QUIZ_DAILY_LIMIT_BY_ROLE.get(role_key, 10)
            today_count = self.session_repo.count_today_sessions(db, current_user.id)
            if isinstance(today_count, int) and today_count >= daily_limit:
                if role_key == UserRole.GUEST_STUDENT:
                    raise APIException(
                        status_code=429,
                        code="GUEST_SESSION_LIMIT_EXCEEDED",
                        message=(
                            f"Tài khoản miễn phí chỉ được làm tối đa {daily_limit} bài đánh giá thích ứng mỗi ngày. "
                            "Nâng cấp khóa học chính thức để mở khóa thêm lượt hoặc quay lại vào ngày mai."
                        ),
                    )
                if role_key == UserRole.GUEST:
                    raise APIException(
                        status_code=429,
                        code="GUEST_SESSION_LIMIT_EXCEEDED",
                        message=(
                            f"Khách truy cập chỉ được làm tối đa {daily_limit} bài test mỗi ngày. "
                            "Vui lòng đăng ký tài khoản để tiếp tục!"
                        ),
                    )
                raise APIException(
                    status_code=429,
                    code="ADAPTIVE_QUIZ_LIMIT_EXCEEDED",
                    message=(
                        f"Bạn đã đạt giới hạn {daily_limit} bài kiểm tra thích ứng hôm nay. "
                        "Vui lòng thử lại vào ngày mai."
                    ),
                )

        # Estimate theta_0 from previous completed sessions in this skill area
        previous_sessions, _ = self.session_repo.list_by_user(
            db, current_user.id, skill_area=normalized_skill, page=1, page_size=1
        )
        theta_0 = 0.0
        if previous_sessions and getattr(previous_sessions[0], "theta_final", None) is not None:
            theta_0 = float(previous_sessions[0].theta_final)

        new_session = AdaptiveQuizSession(
            id=uuid.uuid4(),
            user_id=current_user.id,
            skill_area=normalized_skill,
            purpose=normalized_purpose,
            assignment_id=assignment_id,
            blueprint=blueprint,
            theta_initial=theta_0,
            theta_current=theta_0,
            se_current=1.0,
            items_administered=0,
            max_items=max_items,
            status=AdaptiveSessionStatus.IN_PROGRESS.value,
            theta_history=[],
            started_at=datetime.now(timezone.utc),
            created_by=current_user.id,
        )

        db.add(new_session)
        db.commit()
        db.refresh(new_session)
        return new_session

    def get_session(
        self, db: Session, current_user: User, session_id: UUID
    ) -> AdaptiveQuizSession:
        session = self.session_repo.get_by_id(db, session_id)
        if not session:
            raise APIException(
                status_code=404,
                code="SESSION_NOT_FOUND",
                message="Không tìm thấy phiên làm bài thích ứng",
            )

        is_staff = current_user.role in [
            UserRole.SYSTEM_ADMIN,
            UserRole.CENTER_ADMIN,
            UserRole.OFFICE_ADMIN,
            UserRole.TEACHER,
            UserRole.TA,
        ]
        if session.user_id != current_user.id and not is_staff:
            raise APIException(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Bạn không có quyền truy cập phiên làm bài này",
            )

        return session

    def list_user_sessions(
        self,
        db: Session,
        current_user: User,
        skill_area: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[AdaptiveQuizSession], int]:
        return self.session_repo.list_by_user(
            db, current_user.id, skill_area=skill_area, page=page, page_size=page_size
        )

    def _build_recent_items(self, past_responses: List[AdaptiveQuizResponse]) -> List[Dict[str, Any]]:
        recent: List[Dict[str, Any]] = []
        for r in past_responses[-3:]:
            q = getattr(r, "question", None)
            recent.append(
                {
                    "question_type": _skill_str(getattr(q, "question_type", None)) if q else None,
                    "passage_key": extract_passage_key(q) if q else None,
                    "skill_area": _skill_str(getattr(q, "skill_area", None)) if q else None,
                }
            )
        return recent

    def _should_include_inspector(self, current_user: User) -> bool:
        if getattr(settings, "CAT_DEMO_INSPECTOR", False):
            return True
        role = current_user.role
        if not isinstance(role, UserRole):
            try:
                role = UserRole(str(role))
            except ValueError:
                return False
        return role in STAFF_ROLES

    def get_next_question(
        self, db: Session, current_user: User, session_id: UUID
    ) -> Dict[str, Any]:
        session = self.get_session(db, current_user, session_id)

        if session.status != AdaptiveSessionStatus.IN_PROGRESS.value:
            raise APIException(
                status_code=400,
                code="SESSION_NOT_ACTIVE",
                message="Phiên làm bài này đã hoàn thành hoặc hết hạn",
            )

        should_stop, stop_reason = is_stopping_condition_met(
            se_current=float(session.se_current),
            items_administered=session.items_administered,
            max_items=session.max_items,
        )
        if should_stop:
            self._complete_session(db, session, stop_reason or "se_threshold")
            raise APIException(
                status_code=400,
                code="SESSION_ALREADY_COMPLETED",
                message="Bài thi đã đạt điều kiện dừng và hoàn tất",
            )

        used_responses = self.response_repo.list_by_session(db, session.id)
        used_ids = [
            getattr(r, "question_id", None) or getattr(r, "id", None)
            for r in used_responses
        ]
        used_ids = [uid for uid in used_ids if uid is not None]

        recent_items = self._build_recent_items(used_responses)
        chosen_skill_reason = "single_skill"

        if session.skill_area == "mixed":
            bp = session.blueprint if isinstance(session.blueprint, dict) and session.blueprint else dict(PLACEMENT_BLUEPRINT)
            target_skills = list(bp.keys()) or list(VALID_SINGLE_SKILLS)
            pool_map = self.pool_repo.get_cat_pool_multi(db, target_skills, exclude_ids=used_ids)
            available = {s for s, items in pool_map.items() if items}
            if not available:
                self._complete_session(db, session, "pool_exhausted")
                raise APIException(
                    status_code=400,
                    code="POOL_EXHAUSTED",
                    message="Đã hết câu hỏi thích hợp trong ngân hàng đề, phiên làm bài kết thúc",
                )
            counts: Dict[str, int] = {s: 0 for s in target_skills}
            for r in used_responses:
                q = getattr(r, "question", None)
                sk = _skill_str(getattr(q, "skill_area", None)) if q else ""
                if sk:
                    counts[sk] = counts.get(sk, 0) + 1
            chosen_skill = choose_skill_by_blueprint(counts, bp, available)
            pool = pool_map[chosen_skill]
            chosen_skill_reason = f"blueprint:{chosen_skill}"
        else:
            pool = self.pool_repo.get_cat_pool(db, session.skill_area, exclude_ids=used_ids)

        if not pool:
            self._complete_session(db, session, "pool_exhausted")
            raise APIException(
                status_code=400,
                code="POOL_EXHAUSTED",
                message="Đã hết câu hỏi thích hợp trong ngân hàng đề, phiên làm bài kết thúc",
            )

        selection = select_next_question(
            current_theta=float(session.theta_current),
            candidates=pool,
            used_question_ids=[str(qid) for qid in used_ids],
            recent_items=recent_items,
            top_k=3,
            rng=self._rng,
        )

        if not selection:
            self._complete_session(db, session, "pool_exhausted")
            raise APIException(
                status_code=400,
                code="NO_QUESTION_AVAILABLE",
                message="Không thể chọn câu hỏi tiếp theo",
            )

        selected_item, fisher_info = selection
        context = self._extract_question_context(selected_item)
        item_skill = _skill_str(selected_item.skill_area)
        item_qtype = _skill_str(selected_item.question_type)

        payload: Dict[str, Any] = {
            "question_id": selected_item.id,
            "item_position": session.items_administered + 1,
            "title": selected_item.title,
            "question_text": selected_item.question_text,
            "question_type": item_qtype,
            "skill_area": item_skill,
            "passage_title": context["passage_title"],
            "passage_text": context["passage_text"],
            "instructions": context["instructions"],
            "options": self._normalize_options(selected_item),
            "audio_url": context["audio_url"],
            "image_url": context["image_url"],
            "current_theta": float(session.theta_current),
            "current_se": float(session.se_current),
            "items_administered": session.items_administered,
            "max_items": session.max_items,
        }

        if self._should_include_inspector(current_user):
            payload["inspector"] = {
                "irt_a": round(float(selected_item.irt_discrimination), 4),
                "irt_b": round(float(selected_item.irt_difficulty), 4),
                "irt_c": round(float(selected_item.irt_guessing), 4),
                "fisher_info": fisher_info,
                "selection_reason": f"top3_fisher_content_balanced ({chosen_skill_reason})",
                "skill_area": item_skill,
                "question_type": item_qtype,
            }

        return payload

    def submit_response(
        self,
        db: Session,
        current_user: User,
        session_id: UUID,
        question_id: UUID,
        response_data: Any,
        time_spent_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        session = self.get_session(db, current_user, session_id)

        if session.status != AdaptiveSessionStatus.IN_PROGRESS.value:
            raise APIException(
                status_code=400,
                code="SESSION_NOT_ACTIVE",
                message="Phiên làm bài này đã hoàn thành hoặc hết hạn",
            )

        question = (
            db.query(QuestionBank)
            .filter(QuestionBank.id == question_id, QuestionBank.deleted_at.is_(None))
            .first()
        )
        if not question:
            raise APIException(
                status_code=404,
                code="QUESTION_NOT_FOUND",
                message="Câu hỏi không tồn tại",
            )

        existing_response = (
            db.query(AdaptiveQuizResponse)
            .filter(
                AdaptiveQuizResponse.session_id == session.id,
                AdaptiveQuizResponse.question_id == question.id,
                AdaptiveQuizResponse.deleted_at.is_(None),
            )
            .first()
        )
        if existing_response:
            raise APIException(
                status_code=400,
                code="QUESTION_ALREADY_ANSWERED",
                message="Câu hỏi này đã được trả lời trong phiên hiện tại",
            )

        is_correct = self._check_correctness(question, response_data)

        a_used = float(question.irt_discrimination)
        b_used = float(question.irt_difficulty)
        c_used = float(question.irt_guessing)

        theta_before = float(session.theta_current)
        se_before = float(session.se_current)
        fisher_info = round(fisher_information(theta_before, a_used, b_used, c_used), 6)

        past_responses = self.response_repo.list_by_session(db, session.id)
        response_vector = [
            {
                "a": float(r.irt_a_used),
                "b": float(r.irt_b_used),
                "c": float(r.irt_c_used),
                "is_correct": r.is_correct,
            }
            for r in past_responses
        ]
        response_vector.append(
            {
                "a": a_used,
                "b": b_used,
                "c": c_used,
                "is_correct": is_correct,
            }
        )

        theta_after, se_after = update_theta(theta_before, response_vector)
        item_position = session.items_administered + 1
        item_skill = _skill_str(question.skill_area)
        item_qtype = _skill_str(question.question_type)

        response_record = AdaptiveQuizResponse(
            session_id=session.id,
            question_id=question.id,
            item_position=item_position,
            theta_before=theta_before,
            theta_after=theta_after,
            se_before=se_before,
            se_after=se_after,
            fisher_info_at_selection=fisher_info,
            irt_a_used=a_used,
            irt_b_used=b_used,
            irt_c_used=c_used,
            response_data=response_data if isinstance(response_data, dict) else {"answer": response_data},
            is_correct=is_correct,
            time_spent_seconds=time_spent_seconds,
            created_by=current_user.id,
        )
        db.add(response_record)

        session.items_administered = item_position
        session.theta_current = theta_after
        session.se_current = se_after

        history = list(session.theta_history or [])
        history.append(
            {
                "item_position": item_position,
                "theta": theta_after,
                "se": se_after,
                "is_correct": is_correct,
                "question_id": str(question.id),
                "a": a_used,
                "b": b_used,
                "c": c_used,
                "fisher_info": fisher_info,
                "skill_area": item_skill,
                "question_type": item_qtype,
            }
        )
        session.theta_history = history

        should_stop, stop_reason = is_stopping_condition_met(
            se_current=se_after,
            items_administered=item_position,
            max_items=session.max_items,
        )

        # Phase 3: Save CAT wrong answer idempotently into StudentMistake using a savepoint
        if not is_correct:
            try:
                from app.models.self_study import StudentMistake

                selected_val = (
                    response_data.get("answer") or response_data.get("value")
                    if isinstance(response_data, dict)
                    else response_data
                )
                context_meta = self._extract_question_context(question)
                with db.begin_nested():
                    existing_mistake = (
                        db.query(StudentMistake.id)
                        .filter(
                            StudentMistake.user_id == current_user.id,
                            StudentMistake.question_id == question.id,
                            StudentMistake.attempt_id == session.id,
                            StudentMistake.deleted_at.is_(None),
                        )
                        .first()
                    )
                    if not existing_mistake:
                        db.add(
                            StudentMistake(
                                user_id=current_user.id,
                                question_id=question.id,
                                attempt_id=session.id,
                                skill=item_skill or "reading",
                                question_text=question.question_text,
                                question_options=self._normalize_options(question),
                                passage_text=context_meta.get("passage_text"),
                                selected_answer=str(selected_val) if selected_val is not None else None,
                                correct_answer=str(question.correct_answer or ""),
                                explanation=question.explanation,
                                created_by=current_user.id,
                            )
                        )
                        db.flush()
            except Exception:
                pass

        estimated_band = theta_to_band(theta_after)

        if should_stop:
            db.flush()
            self._complete_session(
                db,
                session,
                stop_reason or "max_items",
                responses_override=list(past_responses) + [response_record],
            )
        else:
            db.commit()

        return {
            "item_position": item_position,
            "is_correct": is_correct,
            "correct_answer": question.correct_answer,
            "explanation": question.explanation,
            "theta_before": theta_before,
            "theta_after": theta_after,
            "se_before": se_before,
            "se_after": se_after,
            "is_finished": should_stop,
            "stop_reason": stop_reason if should_stop else None,
            "estimated_band": estimated_band if should_stop else None,
        }

    def finish_session(
        self,
        db: Session,
        current_user: User,
        session_id: UUID,
        reason: str = "user_quit",
    ) -> Dict[str, Any]:
        session = self.get_session(db, current_user, session_id)
        if session.status == AdaptiveSessionStatus.IN_PROGRESS.value:
            self._complete_session(db, session, reason)

        has_responses = (session.items_administered or 0) > 0
        if has_responses:
            theta_final: Optional[float] = float(
                session.theta_final if session.theta_final is not None else session.theta_current
            )
            se_final: Optional[float] = float(
                session.se_final if session.se_final is not None else session.se_current
            )
            estimated_band: Optional[float] = float(
                session.estimated_band
                if session.estimated_band is not None
                else theta_to_band(float(session.theta_current))
            )
        else:
            theta_final = None
            se_final = None
            estimated_band = None

        return {
            "id": session.id,
            "status": session.status,
            "purpose": session.purpose,
            "theta_final": theta_final,
            "se_final": se_final,
            "estimated_band": estimated_band,
            "items_administered": session.items_administered,
            "stop_reason": session.stop_reason or reason,
            "started_at": session.started_at,
            "completed_at": session.completed_at or datetime.now(timezone.utc),
            "theta_history": session.theta_history or [],
            "skill_breakdown": session.skill_breakdown,
            "report": session.report,
        }

    def get_session_responses(
        self, db: Session, current_user: User, session_id: UUID
    ) -> List[Dict[str, Any]]:
        session = self.get_session(db, current_user, session_id)
        responses = self.response_repo.list_by_session(db, session.id)
        mistake_by_q: Dict[UUID, Any] = {}
        try:
            from app.models.self_study import StudentMistake

            mistakes = (
                db.query(StudentMistake)
                .filter(
                    StudentMistake.user_id == session.user_id,
                    StudentMistake.attempt_id == session.id,
                    StudentMistake.deleted_at.is_(None),
                )
                .all()
            )
            mistake_by_q = {m.question_id: m for m in mistakes if m.question_id}
        except Exception:
            mistake_by_q = {}

        result = []
        for r in responses:
            q = r.question
            question_title = q.title if q else f"Câu hỏi #{r.item_position}"
            resp_data = r.response_data if isinstance(r.response_data, dict) else {}
            student_answer = resp_data.get("answer") or resp_data.get("value")
            m = mistake_by_q.get(r.question_id)
            result.append({
                "id": r.id,
                "item_position": r.item_position,
                "question_id": r.question_id,
                "question_title": question_title,
                "question_text": q.question_text if q else None,
                "skill_area": _skill_str(q.skill_area) if q else None,
                "correct_answer": q.correct_answer if q else None,
                "student_answer": str(student_answer) if student_answer is not None else None,
                "explanation": q.explanation if q else None,
                "mistake_id": m.id if m else None,
                "flashcard_id": m.flashcard_id if m else None,
                "irt_a_used": float(r.irt_a_used),
                "irt_b_used": float(r.irt_b_used),
                "irt_c_used": float(r.irt_c_used),
                "is_correct": r.is_correct,
                "time_spent_seconds": r.time_spent_seconds,
            })
        return result

    def _complete_session(
        self,
        db: Session,
        session: AdaptiveQuizSession,
        reason: str,
        responses_override: Optional[List[Any]] = None,
    ) -> None:
        responses = (
            responses_override
            if responses_override is not None
            else self.response_repo.list_by_session(db, session.id)
        )
        has_responses = (session.items_administered or 0) > 0 or len(responses) > 0
        if not has_responses:
            session.status = AdaptiveSessionStatus.EXPIRED.value
            session.stop_reason = "no_responses"
            session.theta_final = None
            session.se_final = None
            session.estimated_band = None
            session.completed_at = datetime.now(timezone.utc)
            session.skill_breakdown = {}
            session.report = {
                "insufficient_data": True,
                "reason": "Chưa có câu trả lời nào được ghi nhận để ước lượng Band IELTS.",
            }
            db.commit()
            db.refresh(session)
            return

        final_theta = float(session.theta_current)
        final_se = float(session.se_current)
        final_band = theta_to_band(final_theta)

        session.status = AdaptiveSessionStatus.COMPLETED.value
        session.stop_reason = reason
        session.theta_final = final_theta
        session.se_final = final_se
        session.estimated_band = final_band
        session.completed_at = datetime.now(timezone.utc)

        # Compute per-skill ability breakdown from responses + theta_history fallback
        history_skill_by_pos: Dict[int, str] = {}
        for h in (session.theta_history or []):
            if isinstance(h, dict) and h.get("item_position") and h.get("skill_area"):
                history_skill_by_pos[int(h["item_position"])] = str(h["skill_area"])

        breakdown_input: List[Dict[str, Any]] = []
        for r in responses:
            q = getattr(r, "question", None)
            sk = _skill_str(getattr(q, "skill_area", None)) if q else ""
            if not sk:
                sk = history_skill_by_pos.get(int(getattr(r, "item_position", 0)), "")
            if not sk and session.skill_area != "mixed":
                sk = session.skill_area
            breakdown_input.append(
                {
                    "skill_area": sk or "unknown",
                    "a": float(r.irt_a_used),
                    "b": float(r.irt_b_used),
                    "c": float(r.irt_c_used),
                    "is_correct": bool(r.is_correct),
                }
            )
        breakdown = estimate_skill_breakdown(breakdown_input) if breakdown_input else {}
        session.skill_breakdown = breakdown

        report: Dict[str, Any] = dict(session.report or {})
        purpose = getattr(session, "purpose", AdaptiveSessionPurpose.PRACTICE.value)

        if purpose == AdaptiveSessionPurpose.PLACEMENT.value:
            suggested_course = None
            try:
                from app.services.ai.recommendation_service import recommendation_service
                suggested_course = recommendation_service.get_suggested_course(db, float(final_band))
            except Exception:
                suggested_course = None
            report["suggested_course"] = suggested_course
            report["skill_breakdown"] = breakdown

            # Auto-reset admin placement assignment flag after a valid placement completion
            try:
                student = db.query(User).filter(User.id == session.user_id).first()
                if student is not None and isinstance(student.preferences, dict):
                    if student.preferences.get("placement_test_assigned") or student.preferences.get(
                        "require_placement_test"
                    ):
                        prefs = dict(student.preferences)
                        prefs["placement_test_assigned"] = False
                        prefs.pop("require_placement_test", None)
                        prefs["last_placement_completed_at"] = datetime.now(timezone.utc).isoformat()
                        student.preferences = prefs
                        flag_modified(student, "preferences")
            except Exception:
                pass
        elif purpose == AdaptiveSessionPurpose.PROGRESS_CHECK.value:
            cutoff = session.started_at or datetime.now(timezone.utc)
            if session.assignment_id:
                try:
                    from app.models.adaptive_quiz import AdaptiveAssessmentAssignment
                    assign = (
                        db.query(AdaptiveAssessmentAssignment)
                        .filter(AdaptiveAssessmentAssignment.id == session.assignment_id)
                        .first()
                    )
                    if assign and assign.created_at:
                        cutoff = assign.created_at
                except Exception:
                    pass
            prior = self.session_repo.get_latest_completed_before(
                db, session.user_id, session.skill_area, cutoff
            )
            if prior and prior.theta_final is not None:
                prior_theta = float(prior.theta_final)
                prior_band = (
                    float(prior.estimated_band)
                    if prior.estimated_band is not None
                    else theta_to_band(prior_theta)
                )
                report["prior_theta"] = prior_theta
                report["prior_band"] = prior_band
                report["delta_theta"] = round(final_theta - prior_theta, 4)
                report["delta_band"] = round(float(final_band) - prior_band, 1)
            else:
                report.setdefault("prior_theta", None)
                report.setdefault("prior_band", None)
                report.setdefault("delta_theta", None)
                report.setdefault("delta_band", None)

        session.report = report if report else None

        db.commit()
        db.refresh(session)
        try:
            from app.models.streak import StreakActivityType
            from app.services.streak import streak_service
            streak_service.record_activity(
                db=db,
                user_id=session.user_id,
                activity_type=StreakActivityType.ADAPTIVE_QUIZ,
                ref_id=str(session.id),
                xp=20,
            )
        except Exception:
            pass
        # Phase 4: emit roadmap event hook AFTER session commit to protect transaction state
        try:
            from app.services.roadmap.roadmap_service import roadmap_service

            if purpose == AdaptiveSessionPurpose.PLACEMENT.value:
                weakest_skill = None
                if breakdown:
                    weakest_skill = min(
                        breakdown.items(),
                        key=lambda kv: kv[1].get("band", 9.0),
                    )[0]
                roadmap_service.record_learning_event(
                    db=db,
                    student_id=session.user_id,
                    event_type="placement_completed",
                    payload={
                        "estimated_band": float(final_band),
                        "weakest_skill": weakest_skill,
                        "session_id": str(session.id),
                    },
                )
            else:
                roadmap_service.record_learning_event(
                    db=db,
                    student_id=session.user_id,
                    event_type="cat_checkpoint",
                    payload={
                        "estimated_band": float(final_band),
                        "purpose": purpose,
                        "skill_area": session.skill_area,
                        "session_id": str(session.id),
                    },
                )
        except Exception:
            pass
        try:
            from app.services.ai.recommendation_service import recommendation_service

            recommendation_service.invalidate_student_recommendation_cache_sync(
                db, session.user_id
            )
        except Exception:
            pass

    def assign_placement_test(
        self,
        db: Session,
        admin_user: User,
        student_id: UUID,
        assigned: bool = True,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Assign or revoke placement test eligibility for a student."""
        student = (
            db.query(User)
            .filter(User.id == student_id, User.deleted_at.is_(None))
            .first()
        )
        if not student:
            raise APIException(
                status_code=404,
                code="USER_NOT_FOUND",
                message="Không tìm thấy học viên.",
            )

        role_val = getattr(student.role, "value", student.role)
        if role_val not in (UserRole.STUDENT.value, UserRole.GUEST_STUDENT.value):
            raise APIException(
                status_code=400,
                code="INVALID_STUDENT_ROLE",
                message="Chỉ có thể chỉ định bài kiểm tra xếp lớp cho tài khoản học viên.",
            )

        old_prefs = dict(student.preferences or {}) if isinstance(student.preferences, dict) else {}
        new_prefs = dict(old_prefs)
        now_iso = datetime.now(timezone.utc).isoformat()
        clean_note = note.strip() if note and note.strip() else None

        if assigned:
            new_prefs["placement_test_assigned"] = True
            new_prefs["placement_test_assigned_at"] = now_iso
            new_prefs["placement_test_assigned_by"] = str(admin_user.id)
            if clean_note:
                new_prefs["placement_test_note"] = clean_note
            else:
                new_prefs.pop("placement_test_note", None)
        else:
            new_prefs["placement_test_assigned"] = False
            new_prefs.pop("require_placement_test", None)
            new_prefs.pop("placement_test_note", None)

        student.preferences = new_prefs
        flag_modified(student, "preferences")
        db.commit()
        db.refresh(student)

        try:
            from app.models.audit_log import AuditAction, AuditLog

            log = AuditLog(
                user_id=admin_user.id,
                action=AuditAction.UPDATE,
                table_name="users",
                record_id=student.id,
                old_values={
                    "placement_test_assigned": bool(
                        old_prefs.get("placement_test_assigned") or old_prefs.get("require_placement_test")
                    ),
                },
                new_values={
                    "placement_test_assigned": bool(assigned),
                    "placement_test_note": clean_note,
                },
            )
            db.add(log)
            db.commit()
        except Exception:
            db.rollback()

        full_name = f"{student.first_name or ''} {student.last_name or ''}".strip() or student.email
        return {
            "student_id": student.id,
            "student_email": student.email,
            "student_name": full_name,
            "placement_test_assigned": bool(assigned),
            "assigned_at": new_prefs.get("placement_test_assigned_at") if assigned else None,
            "assigned_by": new_prefs.get("placement_test_assigned_by") if assigned else None,
            "note": clean_note if assigned else None,
        }

    def _extract_question_context(self, question: QuestionBank) -> Dict[str, Optional[str]]:
        meta = question.extra_metadata if isinstance(question.extra_metadata, dict) else {}
        passage_title: Optional[str] = meta.get("passage_title")
        passage_text: Optional[str] = meta.get("passage_text") or meta.get("passage")
        instructions: Optional[str] = meta.get("instructions")
        audio_url: Optional[str] = question.audio_url or meta.get("audio_url")
        image_url: Optional[str] = question.image_url or meta.get("image_url")

        skill_val = _skill_str(question.skill_area)

        if question.test_questions:
            tq = question.test_questions[0]
            group = tq.group
            if group:
                if not instructions and group.instructions:
                    instructions = group.instructions
                if not image_url and group.image_url:
                    image_url = group.image_url
                part = group.part
                if part:
                    if not instructions and part.instructions:
                        instructions = part.instructions
                    if not audio_url and part.audio_url:
                        audio_url = part.audio_url
                    if not image_url and part.image_url:
                        image_url = part.image_url
                    passage = part.passage
                    if passage:
                        if not passage_title and passage.title:
                            passage_title = passage.title
                        if not audio_url and passage.audio_url:
                            audio_url = passage.audio_url
                        if not image_url and passage.image_url:
                            image_url = passage.image_url
                        if not passage_text and passage.text_content:
                            if skill_val == "reading" or not audio_url:
                                passage_text = passage.text_content

        return {
            "passage_title": passage_title,
            "passage_text": passage_text,
            "instructions": instructions,
            "audio_url": audio_url,
            "image_url": image_url,
        }

    def _normalize_options(self, question: QuestionBank) -> List[Dict[str, str]]:
        q_type = _skill_str(question.question_type)
        raw_options = question.options

        if not raw_options:
            if q_type == "true_false_not_given":
                return [
                    {"id": "TRUE", "text": "True"},
                    {"id": "FALSE", "text": "False"},
                    {"id": "NOT GIVEN", "text": "Not Given"},
                ]
            if q_type == "yes_no_not_given":
                return [
                    {"id": "YES", "text": "Yes"},
                    {"id": "NO", "text": "No"},
                    {"id": "NOT GIVEN", "text": "Not Given"},
                ]
            return []

        letters = ["A", "B", "C", "D", "E", "F", "G", "H"]
        normalized: List[Dict[str, str]] = []

        if isinstance(raw_options, list):
            for idx, opt in enumerate(raw_options):
                fallback_id = letters[idx] if idx < len(letters) else str(idx + 1)
                if isinstance(opt, dict):
                    raw_id = str(
                        opt.get("id")
                        or opt.get("key")
                        or opt.get("value")
                        or fallback_id
                    ).strip()
                    raw_text = str(
                        opt.get("text")
                        or opt.get("label")
                        or opt.get("content")
                        or raw_id
                    ).strip()
                else:
                    s = str(opt).strip()
                    if len(s) >= 3 and s[0].isalpha() and s[1] in (".", ")"):
                        raw_id = s[0].upper()
                        raw_text = s[2:].strip()
                    else:
                        raw_id = fallback_id
                        raw_text = s

                prefix_dot = f"{raw_id}. "
                prefix_paren = f"{raw_id}) "
                if raw_text.startswith(prefix_dot):
                    raw_text = raw_text[len(prefix_dot):].strip()
                elif raw_text.startswith(prefix_paren):
                    raw_text = raw_text[len(prefix_paren):].strip()

                normalized.append({"id": raw_id, "text": raw_text})

        return normalized

    def _check_correctness(self, question: QuestionBank, response_data: Any) -> bool:
        if response_data is None:
            return False

        def _norm(value: Any) -> str:
            return " ".join(str(value or "").strip().split()).lower()

        if isinstance(response_data, dict):
            raw_student = response_data.get("answer") or response_data.get("value") or ""
        else:
            raw_student = response_data

        student_norm = _norm(raw_student)
        if not student_norm:
            return False

        raw_correct = question.correct_answer
        if isinstance(raw_correct, list):
            if any(student_norm == _norm(item) for item in raw_correct if _norm(item)):
                return True
            correct_norm = _norm(raw_correct[0]) if raw_correct else ""
        else:
            correct_str = str(raw_correct or "").strip()
            correct_norm = _norm(correct_str)
            if student_norm == correct_norm:
                return True
            has_options = isinstance(question.options, list) and len(question.options) > 0
            if not has_options and ("/" in correct_str or "|" in correct_str):
                parts = re.split(r"\s*[/|]\s*", correct_str)
                if any(student_norm == _norm(part) for part in parts if _norm(part)):
                    return True

        if isinstance(question.options, list):
            letters = ["A", "B", "C", "D", "E", "F", "G", "H"]
            for idx, opt in enumerate(question.options):
                fallback_id = letters[idx] if idx < len(letters) else str(idx + 1)
                if isinstance(opt, dict):
                    opt_id = str(opt.get("id") or opt.get("key") or opt.get("value") or fallback_id).strip()
                    opt_text = str(opt.get("text") or opt.get("label") or "").strip()
                    if student_norm in (_norm(opt_id), _norm(opt_text)):
                        if opt.get("is_correct") is True:
                            return True
                        if correct_norm in (_norm(opt_id), _norm(opt_text)):
                            return True

        return False
