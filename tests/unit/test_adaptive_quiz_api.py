import pytest
from unittest.mock import MagicMock
from uuid import uuid4
from fastapi.testclient import TestClient

from app.main import app
from app.models.user import UserRole, UserStatus
from app.models.adaptive_quiz import AdaptiveQuizSession, AdaptiveQuizResponse, AdaptiveSessionStatus
from app.models.test import QuestionBank, QuestionType, SkillArea, DifficultyLevel, ContentStatus
from app.core.database import get_db
from app.dependencies import (
    get_current_active_user,
    require_role,
    require_any_role,
)

client = TestClient(app, base_url="http://testserver/api/v1")


def create_mock_user(role=UserRole.STUDENT):
    user = MagicMock()
    user.id = uuid4()
    user.role = role
    user.status = UserStatus.ACTIVE
    return user


student_user = create_mock_user(UserRole.STUDENT)
guest_user = create_mock_user(UserRole.GUEST_STUDENT)
teacher_user = create_mock_user(UserRole.TEACHER)
admin_user = create_mock_user(UserRole.SYSTEM_ADMIN)


@pytest.fixture(autouse=True)
def cleanup_overrides():
    yield
    app.dependency_overrides.clear()


def override_user(user):
    app.dependency_overrides[get_current_active_user] = lambda: user
    # Also override require_any_role and require_role
    for key in list(app.dependency_overrides.keys()):
        pass


def test_start_session_student(mock_db_session):
    app.dependency_overrides[get_db] = lambda: mock_db_session
    app.dependency_overrides[get_current_active_user] = lambda: student_user

    mock_db_session.query.return_value.filter.return_value.first.return_value = None
    mock_db_session.query.return_value.filter.return_value.order_by.return_value.offset.return_value.limit.return_value.all.return_value = []

    res = client.post(
        "/adaptive-quiz/sessions",
        json={"skill_area": "reading", "max_items": 20},
        headers={"Authorization": "Bearer mock-token"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert data["data"]["skill_area"] == "reading"
    assert data["data"]["status"] == "in_progress"


def test_guest_student_limit(mock_db_session):
    app.dependency_overrides[get_db] = lambda: mock_db_session
    app.dependency_overrides[get_current_active_user] = lambda: guest_user

    # Ensure no active session is resumed before checking the daily limit
    mock_db_session.query.return_value.filter.return_value.first.return_value = None
    mock_db_session.query.return_value.filter.return_value.filter.return_value.first.return_value = None
    # Mock count_today_sessions returns 3
    mock_db_session.query.return_value.filter.return_value.scalar.return_value = 3

    res = client.post(
        "/adaptive-quiz/sessions",
        json={"skill_area": "reading", "max_items": 20},
        headers={"Authorization": "Bearer mock-token"},
    )
    assert res.status_code == 429
    data = res.json()
    assert data["success"] is False
    assert data["error"]["code"] == "GUEST_SESSION_LIMIT_EXCEEDED"
    assert (
        "Tài khoản miễn phí chỉ được làm tối đa 3 bài đánh giá thích ứng mỗi ngày"
        in data["error"]["message"]
    )


def test_next_question_does_not_leak_answers(mock_db_session):
    session_id = uuid4()
    app.dependency_overrides[get_db] = lambda: mock_db_session
    app.dependency_overrides[get_current_active_user] = lambda: student_user

    mock_session = AdaptiveQuizSession(
        id=session_id,
        user_id=student_user.id,
        skill_area="reading",
        theta_current=0.0,
        se_current=1.0,
        items_administered=0,
        max_items=20,
        status="in_progress",
    )

    q_id = uuid4()
    mock_question = QuestionBank(
        id=q_id,
        title="Sample Question",
        question_text="What is X?",
        question_type=QuestionType.MULTIPLE_CHOICE,
        skill_area=SkillArea.READING,
        difficulty_level=DifficultyLevel.MEDIUM,
        options=[{"id": "A", "text": "Option A"}],
        correct_answer="A",
        explanation="Secret explanation",
        irt_discrimination=1.2,
        irt_difficulty=0.1,
        irt_guessing=0.25,
        irt_calibrated=True,
        is_cat_eligible=True,
        status=ContentStatus.ACTIVE,
    )

    def query_side_effect(model):
        m = MagicMock()
        if model == AdaptiveQuizSession:
            m.options.return_value.filter.return_value.first.return_value = mock_session
            m.filter.return_value.first.return_value = mock_session
        elif model == AdaptiveQuizResponse:
            m.options.return_value.filter.return_value.order_by.return_value.all.return_value = []
            m.filter.return_value.all.return_value = []
        elif model == QuestionBank:
            m.filter.return_value.all.return_value = [mock_question]
        return m

    mock_db_session.query.side_effect = query_side_effect

    res = client.get(f"/adaptive-quiz/sessions/{session_id}/next-question")
    assert res.status_code == 200
    data = res.json()["data"]
    assert "correct_answer" not in data
    assert "explanation" not in data
    assert data["title"] == "Sample Question"
    assert data["question_id"] == str(q_id)


def test_rbac_student_cannot_update_irt(mock_db_session):
    q_id = uuid4()
    app.dependency_overrides[get_db] = lambda: mock_db_session
    app.dependency_overrides[get_current_active_user] = lambda: student_user

    res = client.put(
        f"/adaptive-quiz/questions/{q_id}/irt",
        json={"irt_discrimination": 1.5, "irt_difficulty": 0.5, "irt_guessing": 0.25},
    )
    assert res.status_code == 403


def test_rbac_staff_can_view_stats(mock_db_session):
    app.dependency_overrides[get_db] = lambda: mock_db_session
    app.dependency_overrides[get_current_active_user] = lambda: teacher_user

    # Mock count queries for stats
    mock_db_session.query.return_value.filter.return_value.count.return_value = 50
    mock_db_session.query.return_value.filter.return_value.scalar.return_value = 0.5
    mock_db_session.query.return_value.filter.return_value.all.return_value = [(-2.0,), (0.0,), (2.0,)]

    res = client.get("/adaptive-quiz/calibration-stats")
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert "total_questions" in data["data"]
    assert 0.0 <= data["data"]["calibration_rate"] <= 1.0
    assert len(data["data"]["difficulty_bins"]) == 5
    assert "grammar" in data["data"]["by_skill"]
    assert "vocabulary" in data["data"]["by_skill"]


def test_rbac_sysadmin_can_calibrate(mock_db_session):
    app.dependency_overrides[get_db] = lambda: mock_db_session
    app.dependency_overrides[get_current_active_user] = lambda: admin_user

    mock_db_session.query.return_value.filter.return_value.all.return_value = []

    res = client.post(
        "/adaptive-quiz/calibrate",
        json={"min_responses": 20},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert "calibrated_items_count" in data["data"]


def test_submit_response_updates_theta(mock_db_session):
    session_id = uuid4()
    q_id = uuid4()
    app.dependency_overrides[get_db] = lambda: mock_db_session
    app.dependency_overrides[get_current_active_user] = lambda: student_user

    mock_session = AdaptiveQuizSession(
        id=session_id,
        user_id=student_user.id,
        skill_area="reading",
        theta_current=0.0,
        se_current=1.0,
        items_administered=0,
        max_items=20,
        status="in_progress",
        theta_history=[],
    )

    mock_question = QuestionBank(
        id=q_id,
        title="Sample Question",
        question_text="What is X?",
        question_type=QuestionType.MULTIPLE_CHOICE,
        skill_area=SkillArea.READING,
        options=[{"id": "A", "text": "Option A"}],
        correct_answer="A",
        irt_discrimination=1.2,
        irt_difficulty=0.1,
        irt_guessing=0.25,
        irt_calibrated=True,
        is_cat_eligible=True,
        status=ContentStatus.ACTIVE,
    )

    def query_side_effect(model):
        m = MagicMock()
        if model == AdaptiveQuizSession:
            m.options.return_value.filter.return_value.first.return_value = mock_session
            m.filter.return_value.first.return_value = mock_session
        elif model == AdaptiveQuizResponse:
            m.options.return_value.filter.return_value.order_by.return_value.all.return_value = []
            m.filter.return_value.all.return_value = []
            m.filter.return_value.first.return_value = None
        elif model == QuestionBank:
            m.filter.return_value.first.return_value = mock_question
            m.filter.return_value.all.return_value = [mock_question]
        return m

    mock_db_session.query.side_effect = query_side_effect

    res = client.post(
        f"/adaptive-quiz/sessions/{session_id}/responses",
        json={"question_id": str(q_id), "response_data": "A", "time_spent_seconds": 35},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    res_data = data["data"]
    assert res_data["is_correct"] is True
    assert res_data["item_position"] == 1
    assert "theta_after" in res_data
    assert "se_after" in res_data



def test_assignment_endpoints_rbac_and_flow(mock_db_session):
    from unittest.mock import patch
    from datetime import datetime, timezone

    cid = uuid4()
    aid = uuid4()
    app.dependency_overrides[get_db] = lambda: mock_db_session
    app.dependency_overrides[get_current_active_user] = lambda: student_user

    # Student cannot create assignment
    res_forbid = client.post(
        "/adaptive-quiz/assignments",
        json={"class_id": str(cid), "title": "Midterm CAT", "skill_area": "mixed"},
    )
    assert res_forbid.status_code == 403

    # Student can list own assignments
    with patch(
        "app.routers.adaptive_quiz.assignment_service.list_my_assignments",
        return_value=[
            {
                "id": aid,
                "class_id": cid,
                "class_name": "IELTS A",
                "title": "Midterm CAT",
                "skill_area": "mixed",
                "max_items": 20,
                "due_at": None,
                "status": "active",
                "note": None,
                "created_at": datetime.now(timezone.utc),
                "my_session_id": None,
                "my_session_status": "not_started",
                "my_estimated_band": None,
            }
        ],
    ):
        res_my = client.get("/adaptive-quiz/assignments/my")
        assert res_my.status_code == 200
        assert res_my.json()["data"][0]["title"] == "Midterm CAT"

    # Teacher can view report
    app.dependency_overrides[get_current_active_user] = lambda: teacher_user
    with patch(
        "app.routers.adaptive_quiz.assignment_service.get_report",
        return_value={
            "assignment_id": aid,
            "class_id": cid,
            "title": "Midterm CAT",
            "skill_area": "mixed",
            "status": "active",
            "due_at": None,
            "total_students": 1,
            "completed_count": 1,
            "completion_rate": 1.0,
            "band_distribution": [{"band": "6.5", "count": 1}],
            "students": [],
        },
    ):
        res_rep = client.get(f"/adaptive-quiz/assignments/{aid}/report")
        assert res_rep.status_code == 200
        assert res_rep.json()["data"]["completion_rate"] == 1.0


def test_assign_placement_endpoint_rbac_and_notification():
    from unittest.mock import AsyncMock, patch

    office_admin = create_mock_user(UserRole.OFFICE_ADMIN)
    sid = student_user.id

    # Student forbidden
    app.dependency_overrides[get_current_active_user] = lambda: student_user
    res_forbidden = client.post(
        f"/adaptive-quiz/admin/students/{sid}/assign-placement",
        json={"assigned": True},
    )
    assert res_forbidden.status_code == 403

    # Office admin allowed + sends notification
    app.dependency_overrides[get_current_active_user] = lambda: office_admin
    with (
        patch(
            "app.routers.adaptive_quiz.quiz_service.assign_placement_test",
            return_value={
                "student_id": sid,
                "student_email": "student@test.com",
                "student_name": "Test Student",
                "placement_test_assigned": True,
                "assigned_at": "2026-12-30T08:00:00+00:00",
                "assigned_by": str(office_admin.id),
                "note": "Re-test",
            },
        ),
        patch(
            "app.services.system.notification_service.notification_service.send_notification",
            new_callable=AsyncMock,
            return_value=MagicMock(),
        ) as noti_mock,
    ):
        res_ok = client.post(
            f"/adaptive-quiz/admin/students/{sid}/assign-placement",
            json={"assigned": True, "note": "Re-test"},
        )
        assert res_ok.status_code == 200
        assert res_ok.json()["data"]["placement_test_assigned"] is True
        noti_mock.assert_awaited_once()
