"""Phase 1 unit tests for AdaptiveQuizService and AssessmentAssignmentService."""

import random
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from app.core.exceptions import APIException
from app.models.academic import Class, ClassEnrollment, EnrollmentStatus
from app.models.adaptive_quiz import (
    AdaptiveAssessmentAssignment,
    AdaptiveAssignmentStatus,
    AdaptiveQuizResponse,
    AdaptiveQuizSession,
    AdaptiveSessionPurpose,
    AdaptiveSessionStatus,
)
from app.models.session_attendance import ClassSession
from app.models.test import ContentStatus, QuestionBank, QuestionType, SkillArea
from app.models.user import User, UserRole
from app.services.adaptive_quiz.adaptive_quiz_service import AdaptiveQuizService
from app.services.adaptive_quiz.assessment_assignment_service import (
    AssessmentAssignmentService,
)


def _make_user(role=UserRole.STUDENT, prefs=None, full_name="Test User"):
    u = MagicMock()
    u.id = uuid4()
    u.role = role
    u.preferences = prefs or {}
    u.full_name = full_name
    return u


def _make_question(skill=SkillArea.READING, b=0.0, qtype=QuestionType.MULTIPLE_CHOICE, passage_title=None):
    return QuestionBank(
        id=uuid4(),
        title=f"Q {skill.value} {b}",
        question_text="Sample question?",
        question_type=qtype,
        skill_area=skill,
        options=[{"id": "A", "text": "Opt A"}, {"id": "B", "text": "Opt B"}],
        correct_answer="A",
        explanation="Because A.",
        extra_metadata={"passage_title": passage_title} if passage_title else {},
        irt_discrimination=1.4,
        irt_difficulty=b,
        irt_guessing=0.25,
        irt_calibrated=True,
        is_cat_eligible=True,
        status=ContentStatus.ACTIVE,
    )


class TestAdaptiveQuizServicePhase1:
    def test_placement_rejects_enrolled_unassigned_student(self):
        svc = AdaptiveQuizService(rng=random.Random(1))
        user = _make_user(UserRole.STUDENT, prefs={})
        db = MagicMock()
        # Active enrollment exists
        db.query.return_value.filter.return_value.first.return_value = (uuid4(),)

        with pytest.raises(APIException) as exc:
            svc.start_session(db, user, "reading", 20, purpose="placement")
        assert exc.value.status_code == 403
        assert exc.value.code == "PLACEMENT_NOT_ELIGIBLE"

    def test_placement_cooldown_enforced(self):
        svc = AdaptiveQuizService(rng=random.Random(1))
        user = _make_user(UserRole.STUDENT, prefs={})
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None
        svc.session_repo.get_active_session = MagicMock(return_value=None)
        svc.session_repo.count_recent_placement_tests = MagicMock(return_value=1)

        with pytest.raises(APIException) as exc:
            svc.start_session(db, user, "mixed", 20, purpose="placement")
        assert exc.value.status_code == 429
        assert exc.value.code == "PLACEMENT_COOLDOWN"

    def test_placement_forces_mixed_blueprint_and_allows_assigned_override(self):
        svc = AdaptiveQuizService(rng=random.Random(1))
        user = _make_user(UserRole.STUDENT, prefs={"placement_test_assigned": True})
        db = MagicMock()
        svc.session_repo.get_active_session = MagicMock(return_value=None)
        svc.session_repo.count_recent_placement_tests = MagicMock(return_value=2)
        svc.session_repo.count_today_sessions = MagicMock(return_value=0)
        svc.session_repo.list_by_user = MagicMock(return_value=([], 0))

        session = svc.start_session(db, user, "reading", 20, purpose="placement")
        assert session.skill_area == "mixed"
        assert session.purpose == "placement"
        assert session.blueprint == {
            "reading": 0.3,
            "listening": 0.3,
            "grammar": 0.2,
            "vocabulary": 0.2,
        }

    def test_invalid_purpose_and_skill_rejected(self):
        svc = AdaptiveQuizService()
        user = _make_user()
        db = MagicMock()
        with pytest.raises(APIException) as exc1:
            svc.start_session(db, user, "reading", 20, purpose="unknown")
        assert exc1.value.code == "INVALID_SESSION_PURPOSE"

        with pytest.raises(APIException) as exc2:
            svc.start_session(db, user, "writing", 20, purpose="practice")
        assert exc2.value.code == "INVALID_SKILL_AREA"

    def test_progress_check_bypasses_daily_limit(self):
        svc = AdaptiveQuizService()
        user = _make_user(UserRole.GUEST_STUDENT)
        db = MagicMock()
        aid = uuid4()
        svc.session_repo.get_active_session_by_assignment = MagicMock(return_value=None)
        svc.session_repo.count_today_sessions = MagicMock(return_value=99)
        svc.session_repo.list_by_user = MagicMock(return_value=([], 0))

        session = svc.start_session(
            db, user, "mixed", 15, purpose="progress_check", assignment_id=aid
        )
        assert session.assignment_id == aid
        assert session.purpose == "progress_check"
        svc.session_repo.count_today_sessions.assert_not_called()

    def test_guest_student_daily_limit_shows_free_account_upgrade_message(self):
        svc = AdaptiveQuizService()
        user = _make_user(UserRole.GUEST_STUDENT)
        db = MagicMock()
        svc.session_repo.get_active_session = MagicMock(return_value=None)
        svc.session_repo.count_today_sessions = MagicMock(return_value=3)

        with pytest.raises(APIException) as exc:
            svc.start_session(db, user, "reading", 20, purpose="practice")
        assert exc.value.status_code == 429
        assert exc.value.code == "GUEST_SESSION_LIMIT_EXCEEDED"
        assert (
            exc.value.message
            == "Tài khoản miễn phí chỉ được làm tối đa 3 bài đánh giá thích ứng mỗi ngày. "
            "Nâng cấp khóa học chính thức để mở khóa thêm lượt hoặc quay lại vào ngày mai."
        )
        assert "đăng ký tài khoản" not in exc.value.message.lower()

    def test_guest_daily_limit_shows_register_message(self):
        svc = AdaptiveQuizService()
        user = _make_user(UserRole.GUEST)
        db = MagicMock()
        svc.session_repo.get_active_session = MagicMock(return_value=None)
        svc.session_repo.count_today_sessions = MagicMock(return_value=3)

        with pytest.raises(APIException) as exc:
            svc.start_session(db, user, "reading", 20, purpose="practice")
        assert exc.value.status_code == 429
        assert exc.value.code == "GUEST_SESSION_LIMIT_EXCEEDED"
        assert "đăng ký tài khoản" in exc.value.message.lower()

    def test_resume_active_practice_session_bypasses_daily_limit(self):
        svc = AdaptiveQuizService()
        user = _make_user(UserRole.GUEST_STUDENT)
        db = MagicMock()
        existing = AdaptiveQuizSession(
            id=uuid4(),
            user_id=user.id,
            skill_area="reading",
            purpose="practice",
            theta_current=0.0,
            se_current=1.0,
            items_administered=2,
            max_items=20,
            status="in_progress",
            theta_history=[],
        )
        svc.session_repo.get_active_session = MagicMock(return_value=existing)
        svc.session_repo.count_today_sessions = MagicMock(return_value=99)

        resumed = svc.start_session(db, user, "reading", 20, purpose="practice")
        assert resumed is existing
        svc.session_repo.count_today_sessions.assert_not_called()

    def test_mixed_next_question_uses_blueprint_and_returns_inspector_for_staff(self):
        svc = AdaptiveQuizService(rng=random.Random(10))
        staff = _make_user(UserRole.TEACHER)
        db = MagicMock()
        session = AdaptiveQuizSession(
            id=uuid4(),
            user_id=staff.id,
            skill_area="mixed",
            purpose="placement",
            blueprint={"reading": 0.5, "listening": 0.5, "grammar": 0.0, "vocabulary": 0.0},
            theta_current=0.0,
            se_current=1.0,
            items_administered=0,
            max_items=20,
            status="in_progress",
            theta_history=[],
        )
        q_listen = _make_question(SkillArea.LISTENING, b=0.0)
        q_read = _make_question(SkillArea.READING, b=0.0)
        svc.session_repo.get_by_id = MagicMock(return_value=session)
        svc.response_repo.list_by_session = MagicMock(return_value=[])
        svc.pool_repo.get_cat_pool_multi = MagicMock(
            return_value={
                "reading": [q_read],
                "listening": [q_listen],
                "grammar": [],
                "vocabulary": [],
            }
        )

        data = svc.get_next_question(db, staff, session.id)
        assert data["skill_area"] == "listening"
        assert "inspector" in data
        assert data["inspector"]["irt_b"] == 0.0

    def test_mixed_next_question_hides_inspector_for_student_when_disabled(self):
        svc = AdaptiveQuizService(rng=random.Random(10))
        student = _make_user(UserRole.STUDENT)
        db = MagicMock()
        session = AdaptiveQuizSession(
            id=uuid4(),
            user_id=student.id,
            skill_area="reading",
            purpose="practice",
            theta_current=0.0,
            se_current=1.0,
            items_administered=0,
            max_items=20,
            status="in_progress",
            theta_history=[],
        )
        q_read = _make_question(SkillArea.READING, b=0.0)
        svc.session_repo.get_by_id = MagicMock(return_value=session)
        svc.response_repo.list_by_session = MagicMock(return_value=[])
        svc.pool_repo.get_cat_pool = MagicMock(return_value=[q_read])

        with patch("app.services.adaptive_quiz.adaptive_quiz_service.settings.CAT_DEMO_INSPECTOR", False):
            data = svc.get_next_question(db, student, session.id)
        assert "inspector" not in data

    def test_complete_placement_populates_skill_breakdown_and_suggested_course(self):
        svc = AdaptiveQuizService()
        student = _make_user(UserRole.STUDENT)
        db = MagicMock()
        session = AdaptiveQuizSession(
            id=uuid4(),
            user_id=student.id,
            skill_area="mixed",
            purpose="placement",
            theta_current=0.4,
            se_current=0.28,
            items_administered=1,
            max_items=20,
            status="in_progress",
            theta_history=[],
        )
        q = _make_question(SkillArea.READING, b=0.2)
        resp = AdaptiveQuizResponse(
            session_id=session.id,
            question_id=q.id,
            item_position=1,
            theta_before=0.0,
            theta_after=0.4,
            se_before=1.0,
            se_after=0.28,
            irt_a_used=1.4,
            irt_b_used=0.2,
            irt_c_used=0.25,
            response_data={"answer": "A"},
            is_correct=True,
        )
        resp.question = q
        svc.session_repo.get_by_id = MagicMock(return_value=session)

        fake_course = {"id": str(uuid4()), "name": "IELTS Upper-Int", "level": "upper_intermediate", "description": ""}
        with patch(
            "app.services.ai.recommendation_service.recommendation_service.get_suggested_course",
            return_value=fake_course,
        ):
            svc._complete_session(db, session, "se_threshold", responses_override=[resp])

        assert session.status == AdaptiveSessionStatus.COMPLETED.value
        assert "reading" in session.skill_breakdown
        assert session.report["suggested_course"] == fake_course

    def test_complete_progress_check_computes_delta(self):
        svc = AdaptiveQuizService()
        student = _make_user(UserRole.STUDENT)
        db = MagicMock()
        session = AdaptiveQuizSession(
            id=uuid4(),
            user_id=student.id,
            skill_area="reading",
            purpose="progress_check",
            assignment_id=None,
            theta_current=0.9,
            se_current=0.27,
            items_administered=1,
            max_items=20,
            status="in_progress",
            started_at=datetime.now(timezone.utc),
            theta_history=[],
        )
        prior = AdaptiveQuizSession(
            id=uuid4(),
            user_id=student.id,
            skill_area="reading",
            theta_final=0.1,
            estimated_band=6.5,
            status="completed",
        )
        svc.session_repo.get_latest_completed_before = MagicMock(return_value=prior)
        svc.response_repo.list_by_session = MagicMock(return_value=[])

        svc._complete_session(db, session, "se_threshold", responses_override=[])
        assert session.report["prior_band"] == 6.5
        assert abs(session.report["delta_theta"] - 0.8) < 1e-4

    def test_normalize_options_and_correctness(self):
        svc = AdaptiveQuizService()
        q_tfng = _make_question(qtype=QuestionType.TRUE_FALSE_NOT_GIVEN)
        q_tfng.options = None
        opts = svc._normalize_options(q_tfng)
        assert [o["id"] for o in opts] == ["TRUE", "FALSE", "NOT GIVEN"]

        q_yn = _make_question(qtype=QuestionType.YES_NO_NOT_GIVEN)
        q_yn.options = None
        assert [o["id"] for o in svc._normalize_options(q_yn)] == ["YES", "NO", "NOT GIVEN"]

        q_str = _make_question()
        q_str.options = ["A. First choice", "B) Second choice"]
        q_str.correct_answer = "B"
        norm = svc._normalize_options(q_str)
        assert norm == [{"id": "A", "text": "First choice"}, {"id": "B", "text": "Second choice"}]
        assert svc._check_correctness(q_str, {"answer": "b"}) is True
        assert svc._check_correctness(q_str, "") is False
        assert svc._check_correctness(q_str, None) is False

    def test_submit_response_records_irt_and_skill_in_theta_history(self):
        svc = AdaptiveQuizService()
        student = _make_user(UserRole.STUDENT)
        db = MagicMock()
        session = AdaptiveQuizSession(
            id=uuid4(),
            user_id=student.id,
            skill_area="reading",
            purpose="practice",
            theta_current=0.0,
            se_current=1.0,
            items_administered=0,
            max_items=20,
            status="in_progress",
            theta_history=[],
        )
        q = _make_question(SkillArea.READING, b=0.25)
        svc.session_repo.get_by_id = MagicMock(return_value=session)
        svc.response_repo.list_by_session = MagicMock(return_value=[])

        def query_side(model):
            m = MagicMock()
            if model == QuestionBank:
                m.filter.return_value.first.return_value = q
            elif model == AdaptiveQuizResponse:
                m.filter.return_value.first.return_value = None
            return m

        db.query.side_effect = query_side
        res = svc.submit_response(db, student, session.id, q.id, "A", 12)
        assert res["is_correct"] is True
        h = session.theta_history[0]
        assert h["b"] == 0.25
        assert h["skill_area"] == "reading"
        assert h["question_type"] == "multiple_choice"
        assert h["fisher_info"] > 0

    def test_get_session_denies_other_student(self):
        svc = AdaptiveQuizService()
        owner = _make_user(UserRole.STUDENT)
        intruder = _make_user(UserRole.STUDENT)
        session = AdaptiveQuizSession(
            id=uuid4(), user_id=owner.id, skill_area="reading",
            theta_current=0.0, se_current=1.0, items_administered=0, max_items=20, status="in_progress"
        )
        svc.session_repo.get_by_id = MagicMock(return_value=session)
        with pytest.raises(APIException) as exc:
            svc.get_session(MagicMock(), intruder, session.id)
        assert exc.value.status_code == 403

    def test_finish_session_returns_report_and_breakdown(self):
        svc = AdaptiveQuizService()
        student = _make_user(UserRole.STUDENT)
        session = AdaptiveQuizSession(
            id=uuid4(), user_id=student.id, skill_area="reading", purpose="practice",
            theta_current=0.5, se_current=0.25, items_administered=8, max_items=20,
            status="in_progress", started_at=datetime.now(timezone.utc), theta_history=[],
        )
        svc.session_repo.get_by_id = MagicMock(return_value=session)
        svc.response_repo.list_by_session = MagicMock(return_value=[])
        res = svc.finish_session(MagicMock(), student, session.id)
        assert res["status"] == "completed"
        assert res["stop_reason"] == "user_quit"
        assert res["estimated_band"] == 7.5


class TestAssessmentAssignmentService:
    @pytest.mark.asyncio
    async def test_create_assignment_teacher_not_of_class_forbidden(self):
        svc = AssessmentAssignmentService()
        teacher = _make_user(UserRole.TEACHER)
        class_obj = Class(id=uuid4(), name="IELTS A1", teacher_id=uuid4(), ta_id=None, substitute_teacher_id=None)
        db = MagicMock()

        def query_side(model):
            m = MagicMock()
            if model is Class:
                m.filter.return_value.first.return_value = class_obj
            elif model is ClassSession.id or model is ClassSession:
                m.filter.return_value.first.return_value = None
            return m

        db.query.side_effect = query_side
        with pytest.raises(APIException) as exc:
            await svc.create_assignment(db, teacher, class_obj.id, "Midterm CAT")
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_create_assignment_owner_succeeds_and_notifies(self):
        svc = AssessmentAssignmentService()
        teacher = _make_user(UserRole.TEACHER)
        stu_id = uuid4()
        class_obj = Class(id=uuid4(), name="IELTS B1", teacher_id=teacher.id, ta_id=None, substitute_teacher_id=None)
        enrollment = MagicMock(student_id=stu_id)
        db = MagicMock()

        def query_side(model):
            m = MagicMock()
            if model == Class:
                m.filter.return_value.first.return_value = class_obj
            elif model == ClassEnrollment:
                m.filter.return_value.all.return_value = [enrollment]
            return m

        db.query.side_effect = query_side
        with patch("app.services.system.notification_service.notification_service.broadcast_notification") as mock_notify:
            assignment = await svc.create_assignment(db, teacher, class_obj.id, "Midterm CAT", "mixed", 15)
        assert assignment.title == "Midterm CAT"
        assert assignment.status == AdaptiveAssignmentStatus.ACTIVE.value
        mock_notify.assert_awaited_once()

    def test_list_my_assignments_and_start_flow(self):
        quiz_svc = MagicMock()
        started_session = MagicMock(id=uuid4())
        quiz_svc.start_session.return_value = started_session
        svc = AssessmentAssignmentService(quiz_service=quiz_svc)

        student = _make_user(UserRole.STUDENT)
        cid = uuid4()
        aid = uuid4()
        cls = Class(id=cid, name="IELTS 6.5")
        enrollment = MagicMock(class_id=cid, student_id=student.id)
        assignment = AdaptiveAssessmentAssignment(
            id=aid,
            class_id=cid,
            title="Midterm Check",
            skill_area="mixed",
            max_items=15,
            due_at=datetime.now(timezone.utc) + timedelta(days=2),
            status="active",
        )
        db = MagicMock()

        def query_side(model):
            m = MagicMock()
            if model is ClassEnrollment:
                m.filter.return_value.all.return_value = [enrollment]
            elif model is ClassEnrollment.id:
                m.filter.return_value.first.return_value = (uuid4(),)
            elif model is Class:
                m.filter.return_value.all.return_value = [cls]
            return m

        db.query.side_effect = query_side
        svc.assignment_repo.list_by_class_ids = MagicMock(return_value=[assignment])
        svc.assignment_repo.get_by_id = MagicMock(return_value=assignment)
        svc.session_repo.get_latest_session_by_assignment = MagicMock(return_value=None)

        my_list = svc.list_my_assignments(db, student)
        assert len(my_list) == 1
        assert my_list[0]["my_session_status"] == "not_started"
        assert my_list[0]["class_name"] == "IELTS 6.5"

        sess = svc.start_assignment(db, student, aid)
        assert sess == started_session
        quiz_svc.start_session.assert_called_once()

    def test_start_assignment_rejects_overdue_and_closed(self):
        svc = AssessmentAssignmentService()
        student = _make_user(UserRole.STUDENT)
        aid = uuid4()
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = (uuid4(),)

        overdue = AdaptiveAssessmentAssignment(
            id=aid, class_id=uuid4(), title="Old", skill_area="reading", max_items=15,
            due_at=datetime.now(timezone.utc) - timedelta(hours=1), status="active",
        )
        svc.assignment_repo.get_by_id = MagicMock(return_value=overdue)
        with pytest.raises(APIException) as exc1:
            svc.start_assignment(db, student, aid)
        assert exc1.value.code == "ASSIGNMENT_OVERDUE"

        closed = AdaptiveAssessmentAssignment(
            id=aid, class_id=uuid4(), title="Closed", skill_area="reading", max_items=15,
            due_at=None, status="closed",
        )
        svc.assignment_repo.get_by_id = MagicMock(return_value=closed)
        with pytest.raises(APIException) as exc2:
            svc.start_assignment(db, student, aid)
        assert exc2.value.code == "ASSIGNMENT_CLOSED"

    def test_get_report_computes_histogram_and_delta(self):
        svc = AssessmentAssignmentService()
        admin = _make_user(UserRole.SYSTEM_ADMIN)
        cid = uuid4()
        aid = uuid4()
        s1_id, s2_id = uuid4(), uuid4()
        u1 = MagicMock(id=s1_id, full_name="Nguyen An")
        u2 = MagicMock(id=s2_id, full_name="Tran Binh")
        class_obj = Class(id=cid, name="IELTS 7.0", teacher_id=uuid4())
        assignment = AdaptiveAssessmentAssignment(
            id=aid, class_id=cid, title="Progress #1", skill_area="reading",
            max_items=20, status="active", created_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        sess1 = AdaptiveQuizSession(
            id=uuid4(), user_id=s1_id, skill_area="reading", assignment_id=aid,
            status="completed", theta_current=0.6, theta_final=0.6, se_current=0.25, se_final=0.25,
            estimated_band=7.5, report={"prior_band": 6.5, "delta_theta": 0.55},
        )
        db = MagicMock()

        def query_side(model):
            m = MagicMock()
            if model == Class:
                m.filter.return_value.first.return_value = class_obj
            elif model == ClassEnrollment:
                m.filter.return_value.all.return_value = [
                    MagicMock(student_id=s1_id),
                    MagicMock(student_id=s2_id),
                ]
            elif model == User:
                m.filter.return_value.all.return_value = [u1, u2]
            return m

        db.query.side_effect = query_side
        svc.assignment_repo.get_by_id = MagicMock(return_value=assignment)
        svc.session_repo.list_sessions_for_assignment = MagicMock(return_value=[sess1])

        report = svc.get_report(db, admin, aid)
        assert report["total_students"] == 2
        assert report["completed_count"] == 1
        assert report["completion_rate"] == 0.5
        band_75 = next(b for b in report["band_distribution"] if b["band"] == "7.5")
        assert band_75["count"] == 1
        by_id = {r["student_id"]: r for r in report["students"]}
        assert by_id[s1_id]["delta_theta"] == 0.55
        assert by_id[s2_id]["status"] == "not_started"
        # No email/PII leaked
        assert "email" not in by_id[s1_id]

    def test_list_for_class_and_close_assignment(self):
        svc = AssessmentAssignmentService()
        admin = _make_user(UserRole.CENTER_ADMIN)
        cid, aid = uuid4(), uuid4()
        class_obj = Class(id=cid, name="IELTS C1", teacher_id=uuid4())
        assignment = AdaptiveAssessmentAssignment(
            id=aid, class_id=cid, title="Final Check", skill_area="mixed",
            max_items=20, status="active", created_at=datetime.now(timezone.utc),
        )
        completed_sess = AdaptiveQuizSession(id=uuid4(), user_id=uuid4(), status="completed")
        db = MagicMock()

        def query_side(model):
            m = MagicMock()
            if model == Class:
                m.filter.return_value.first.return_value = class_obj
            elif model == ClassEnrollment:
                m.filter.return_value.all.return_value = [MagicMock(student_id=completed_sess.user_id)]
            return m

        db.query.side_effect = query_side
        svc.assignment_repo.list_by_class = MagicMock(return_value=[assignment])
        svc.assignment_repo.get_by_id = MagicMock(return_value=assignment)
        svc.session_repo.list_sessions_for_assignment = MagicMock(return_value=[completed_sess])

        listed = svc.list_for_class(db, admin, cid)
        assert len(listed) == 1
        assert listed[0]["completed_count"] == 1

        closed = svc.close_assignment(db, admin, aid)
        assert closed.status == "closed"


    def test_extract_question_context_with_nested_passage_and_group(self):
        svc = AdaptiveQuizService()
        q = _make_question(SkillArea.READING, b=0.0)
        q.audio_url = None
        q.image_url = None
        q.extra_metadata = {}

        passage = MagicMock(title="Solar Grid", text_content="Long text...", audio_url=None, image_url="https://img/p.png")
        part = MagicMock(instructions="Read carefully", audio_url=None, image_url=None, passage=passage)
        group = MagicMock(instructions=None, image_url=None, part=part)
        tq = MagicMock(group=group)
        q.test_questions = [tq]

        ctx = svc._extract_question_context(q)
        assert ctx["passage_title"] == "Solar Grid"
        assert ctx["passage_text"] == "Long text..."
        assert ctx["instructions"] == "Read carefully"
        assert ctx["image_url"] == "https://img/p.png"

    def test_get_next_question_pool_exhausted_and_stopping_rule(self):
        svc = AdaptiveQuizService()
        student = _make_user(UserRole.STUDENT)
        db = MagicMock()
        s_stop = AdaptiveQuizSession(
            id=uuid4(), user_id=student.id, skill_area="reading", purpose="practice",
            theta_current=0.5, se_current=0.25, items_administered=10, max_items=20,
            status="in_progress", theta_history=[],
        )
        svc.session_repo.get_by_id = MagicMock(return_value=s_stop)
        svc.response_repo.list_by_session = MagicMock(return_value=[])
        with pytest.raises(APIException) as exc_stop:
            svc.get_next_question(db, student, s_stop.id)
        assert exc_stop.value.code == "SESSION_ALREADY_COMPLETED"

        s_empty = AdaptiveQuizSession(
            id=uuid4(), user_id=student.id, skill_area="reading", purpose="practice",
            theta_current=0.0, se_current=0.8, items_administered=0, max_items=20,
            status="in_progress", theta_history=[],
        )
        svc.session_repo.get_by_id = MagicMock(return_value=s_empty)
        svc.pool_repo.get_cat_pool = MagicMock(return_value=[])
        with pytest.raises(APIException) as exc_empty:
            svc.get_next_question(db, student, s_empty.id)
        assert exc_empty.value.code == "POOL_EXHAUSTED"

    def test_get_next_question_mixed_pool_exhausted_and_recent_items(self):
        svc = AdaptiveQuizService()
        student = _make_user(UserRole.STUDENT)
        db = MagicMock()
        s_mixed = AdaptiveQuizSession(
            id=uuid4(), user_id=student.id, skill_area="mixed", purpose="placement",
            blueprint={"reading": 0.5, "listening": 0.5},
            theta_current=0.0, se_current=0.8, items_administered=1, max_items=20,
            status="in_progress", theta_history=[],
        )
        past_q = _make_question(SkillArea.READING, b=0.0, passage_title="Passage 1")
        past_resp = MagicMock(question_id=past_q.id, question=past_q)
        svc.session_repo.get_by_id = MagicMock(return_value=s_mixed)
        svc.response_repo.list_by_session = MagicMock(return_value=[past_resp])
        svc.pool_repo.get_cat_pool_multi = MagicMock(return_value={"reading": [], "listening": []})
        with pytest.raises(APIException) as exc:
            svc.get_next_question(db, student, s_mixed.id)
        assert exc.value.code == "POOL_EXHAUSTED"

        recent = svc._build_recent_items([past_resp])
        assert recent[0]["passage_key"] == "passage 1"

    def test_submit_response_errors_and_dict_option_correctness(self):
        svc = AdaptiveQuizService()
        student = _make_user(UserRole.STUDENT)
        db = MagicMock()
        s_done = AdaptiveQuizSession(
            id=uuid4(), user_id=student.id, skill_area="reading", status="completed"
        )
        svc.session_repo.get_by_id = MagicMock(return_value=s_done)
        with pytest.raises(APIException) as exc1:
            svc.submit_response(db, student, s_done.id, uuid4(), "A")
        assert exc1.value.code == "SESSION_NOT_ACTIVE"

        s_active = AdaptiveQuizSession(
            id=uuid4(), user_id=student.id, skill_area="reading", purpose="practice",
            theta_current=0.0, se_current=0.8, items_administered=0, max_items=20,
            status="in_progress", theta_history=[],
        )
        svc.session_repo.get_by_id = MagicMock(return_value=s_active)
        db.query.return_value.filter.return_value.first.return_value = None
        with pytest.raises(APIException) as exc2:
            svc.submit_response(db, student, s_active.id, uuid4(), "A")
        assert exc2.value.code == "QUESTION_NOT_FOUND"

        q_dict = _make_question()
        q_dict.options = [{"id": "A", "text": "Alpha", "is_correct": True}, {"id": "B", "text": "Beta"}]
        q_dict.correct_answer = "Alpha"
        assert svc._check_correctness(q_dict, "Alpha") is True
        assert svc._check_correctness(q_dict, "A") is True
        assert svc._check_correctness(q_dict, "B") is False

    def test_get_session_responses_and_list_user_sessions(self):
        svc = AdaptiveQuizService()
        student = _make_user(UserRole.STUDENT)
        s = AdaptiveQuizSession(
            id=uuid4(), user_id=student.id, skill_area="reading", status="completed"
        )
        q = _make_question()
        r = AdaptiveQuizResponse(
            id=uuid4(), session_id=s.id, question_id=q.id, item_position=1,
            irt_a_used=1.2, irt_b_used=0.3, irt_c_used=0.25, is_correct=True, time_spent_seconds=10,
        )
        r.question = q
        svc.session_repo.get_by_id = MagicMock(return_value=s)
        svc.response_repo.list_by_session = MagicMock(return_value=[r])
        svc.session_repo.list_by_user = MagicMock(return_value=([s], 1))

        details = svc.get_session_responses(MagicMock(), student, s.id)
        assert len(details) == 1
        assert details[0]["question_title"] == q.title

        items, total = svc.list_user_sessions(MagicMock(), student)
        assert total == 1 and len(items) == 1

    def test_finish_session_with_zero_responses_marks_expired_without_band(self):
        svc = AdaptiveQuizService()
        student = _make_user(UserRole.STUDENT)
        session = AdaptiveQuizSession(
            id=uuid4(),
            user_id=student.id,
            skill_area="mixed",
            purpose="placement",
            theta_current=0.0,
            se_current=1.0,
            items_administered=0,
            max_items=20,
            status="in_progress",
            theta_history=[],
            started_at=datetime.now(timezone.utc),
        )
        svc.session_repo.get_by_id = MagicMock(return_value=session)
        svc.response_repo.list_by_session = MagicMock(return_value=[])
        db = MagicMock()

        with (
            patch("app.services.streak.streak_service.streak_service.record_activity") as streak_mock,
            patch("app.services.roadmap.roadmap_service.roadmap_service.record_learning_event") as roadmap_mock,
        ):
            res = svc.finish_session(db, student, session.id)

        assert res["status"] == "expired"
        assert res["stop_reason"] == "no_responses"
        assert res["estimated_band"] is None
        assert res["theta_final"] is None
        assert res["se_final"] is None
        assert res["report"]["insufficient_data"] is True
        streak_mock.assert_not_called()
        roadmap_mock.assert_not_called()

    def test_complete_placement_auto_resets_assignment_flag(self):
        svc = AdaptiveQuizService()
        student = _make_user(UserRole.STUDENT)
        student.preferences = {"placement_test_assigned": True, "require_placement_test": True, "target_band": 7.0}
        session = AdaptiveQuizSession(
            id=uuid4(),
            user_id=student.id,
            skill_area="mixed",
            purpose="placement",
            theta_current=0.5,
            se_current=0.25,
            items_administered=1,
            max_items=20,
            status="in_progress",
            theta_history=[{"item_position": 1, "skill_area": "reading"}],
            started_at=datetime.now(timezone.utc),
        )
        q = _make_question()
        resp = AdaptiveQuizResponse(
            id=uuid4(), session_id=session.id, question_id=q.id, item_position=1,
            irt_a_used=1.2, irt_b_used=0.3, irt_c_used=0.25, is_correct=True, time_spent_seconds=12,
        )
        resp.question = q
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = student
        svc.response_repo.list_by_session = MagicMock(return_value=[resp])

        with patch("app.services.ai.recommendation_service.recommendation_service.get_suggested_course", return_value=None):
            svc._complete_session(db, session, "se_threshold")

        assert student.preferences["placement_test_assigned"] is False
        assert "require_placement_test" not in student.preferences
        assert student.preferences["target_band"] == 7.0
        assert "last_placement_completed_at" in student.preferences

    def test_assign_placement_test_assign_revoke_and_errors(self):
        svc = AdaptiveQuizService()
        admin = _make_user(UserRole.OFFICE_ADMIN)
        student = _make_user(UserRole.STUDENT)
        student.preferences = {"target_band": 6.5}
        teacher = _make_user(UserRole.TEACHER)
        db = MagicMock()

        # Assign True
        db.query.return_value.filter.return_value.first.return_value = student
        res_on = svc.assign_placement_test(db, admin, student.id, assigned=True, note="Kiểm tra lại đầu kỳ")
        assert res_on["placement_test_assigned"] is True
        assert res_on["note"] == "Kiểm tra lại đầu kỳ"
        assert student.preferences["placement_test_assigned"] is True
        assert student.preferences["target_band"] == 6.5

        # Revoke False
        res_off = svc.assign_placement_test(db, admin, student.id, assigned=False)
        assert res_off["placement_test_assigned"] is False
        assert student.preferences["placement_test_assigned"] is False
        assert student.preferences["target_band"] == 6.5

        # Non-student role -> 400
        db.query.return_value.filter.return_value.first.return_value = teacher
        with pytest.raises(APIException) as exc_role:
            svc.assign_placement_test(db, admin, teacher.id, assigned=True)
        assert exc_role.value.status_code == 400
        assert exc_role.value.code == "INVALID_STUDENT_ROLE"

        # Missing user -> 404
        db.query.return_value.filter.return_value.first.return_value = None
        with pytest.raises(APIException) as exc_404:
            svc.assign_placement_test(db, admin, uuid4(), assigned=True)
        assert exc_404.value.status_code == 404
        assert exc_404.value.code == "USER_NOT_FOUND"
