from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from app.core import config as app_config
from app.core.database import get_db
from app.dependencies import get_current_user_optional
from app.main import app
from app.models.session_attendance import SessionStatus
from app.models.user import UserRole
from app.services.ai.agent_tools_service import AgentToolsService

client = TestClient(app, base_url="http://testserver/api/v1")


@pytest.fixture(autouse=True)
def cleanup_overrides():
    yield
    app.dependency_overrides.clear()


def _make_user(role: UserRole, deleted_at=None):
    return SimpleNamespace(
        id=uuid4(),
        email=f"{role.value}@example.com",
        first_name="Test",
        last_name=role.value.title(),
        role=role,
        deleted_at=deleted_at,
    )


def _chainable_query(*, all_return=None, first_return=None, count_return=0, scalar_return=0):
    q = MagicMock()
    q.filter.return_value = q
    q.join.return_value = q
    q.options.return_value = q
    q.order_by.return_value = q
    q.limit.return_value = q
    q.count.return_value = count_return
    q.scalar.return_value = scalar_return
    q.first.return_value = first_return
    q.all.return_value = all_return if all_return is not None else []
    return q


def _filter_sql_text(query_mock) -> str:
    dialect = postgresql.dialect()
    parts = []
    for call in query_mock.filter.call_args_list:
        for arg in call.args:
            try:
                parts.append(str(arg.compile(dialect=dialect)))
            except Exception:
                parts.append(str(arg))
    return " ".join(parts)


def test_service_get_teacher_schedule_scoped_and_date_fallback():
    staff = _make_user(UserRole.TEACHER)
    class_id = uuid4()
    session_1 = SimpleNamespace(
        id=uuid4(),
        class_id=class_id,
        session_class=SimpleNamespace(name="IELTS Intensive K12"),
        session_date=date(2026, 12, 15),
        start_time=time(18, 30),
        end_time=time(20, 30),
        room=SimpleNamespace(name="Room 302"),
        topic="Writing Task 2 Coherence",
        status=SessionStatus.SCHEDULED,
    )
    q = _chainable_query(all_return=[session_1])
    db = MagicMock()
    db.query.return_value = q

    svc = AgentToolsService()
    res = svc.get_teacher_schedule(
        db,
        staff,
        date_from="2026-12-14",
        date_to="2026-12-21",
    )

    assert res["date_from"] == "2026-12-14"
    assert res["date_to"] == "2026-12-21"
    assert res["total_sessions"] == 1
    assert res["sessions"][0] == {
        "session_id": str(session_1.id),
        "class_id": str(class_id),
        "class_name": "IELTS Intensive K12",
        "date": "2026-12-15",
        "start_time": "18:30",
        "end_time": "20:30",
        "room_name": "Room 302",
        "topic": "Writing Task 2 Coherence",
        "status": "scheduled",
    }
    q.limit.assert_called_with(30)

    sql_text = _filter_sql_text(q)
    assert "class_sessions.deleted_at IS NULL" in sql_text
    assert "classes.deleted_at IS NULL" in sql_text
    assert "class_sessions.teacher_id =" in sql_text
    assert "class_sessions.substitute_teacher_id =" in sql_text
    assert "classes.ta_id =" in sql_text

    # Invalid date strings safely fall back to today .. today + 7 days
    q_fallback = _chainable_query(all_return=[])
    db_fallback = MagicMock()
    db_fallback.query.return_value = q_fallback
    res_fallback = svc.get_teacher_schedule(
        db_fallback,
        staff,
        date_from="not-a-date",
        date_to="2026-99-99",
    )
    expected_start = date.today()
    expected_end = expected_start + timedelta(days=7)
    assert res_fallback == {
        "date_from": expected_start.isoformat(),
        "date_to": expected_end.isoformat(),
        "total_sessions": 0,
        "sessions": [],
    }


def test_service_get_teacher_pending_grading_empty_and_no_pii():
    staff = _make_user(UserRole.TA)
    svc = AgentToolsService()

    # Case 1: no classes assigned to teacher/TA
    q_no_classes = _chainable_query(all_return=[])
    db_empty = MagicMock()
    db_empty.query.return_value = q_no_classes
    assert svc.get_teacher_pending_grading(db_empty, staff) == {
        "pending_count": 0,
        "pending_attempts": [],
    }
    assert db_empty.query.call_count == 1

    # Case 2: classes assigned, returns aggregate count + top 10 without student PII
    cls_id = uuid4()
    test_id = uuid4()
    submitted = datetime(2026, 12, 14, 9, 15, tzinfo=timezone.utc)
    attempt = SimpleNamespace(
        id=uuid4(),
        test_id=test_id,
        test=SimpleNamespace(title="IELTS Writing Mock 04", class_id=cls_id),
        submitted_at=submitted,
    )
    q_classes = _chainable_query(all_return=[(cls_id,)])
    q_attempts = _chainable_query(all_return=[attempt], count_return=14)
    db = MagicMock()
    db.query.side_effect = [q_classes, q_attempts]

    res = svc.get_teacher_pending_grading(db, staff)

    assert res["pending_count"] == 14
    assert len(res["pending_attempts"]) == 1
    item = res["pending_attempts"][0]
    assert item == {
        "attempt_id": str(attempt.id),
        "test_id": str(test_id),
        "test_title": "IELTS Writing Mock 04",
        "class_id": str(cls_id),
        "submitted_at": submitted.isoformat(),
    }
    for forbidden_key in ("email", "phone", "student_id", "student_name", "first_name", "last_name"):
        assert forbidden_key not in item

    q_attempts.limit.assert_called_with(10)

    cls_sql = _filter_sql_text(q_classes)
    assert "classes.deleted_at IS NULL" in cls_sql
    assert "classes.teacher_id =" in cls_sql
    assert "classes.substitute_teacher_id =" in cls_sql
    assert "classes.ta_id =" in cls_sql

    att_sql = _filter_sql_text(q_attempts)
    assert "tests.deleted_at IS NULL" in att_sql
    assert "test_attempts.deleted_at IS NULL" in att_sql
    assert "test_attempts.status =" in att_sql
    assert "EXISTS" in att_sql
    assert "test_responses.deleted_at IS NULL" in att_sql
    assert "test_responses.auto_graded IS false" in att_sql
    assert "test_responses.teacher_band_score IS NULL" in att_sql


def test_service_get_admin_operations_summary_aggregate_only_and_fill_rate():
    admin = _make_user(UserRole.CENTER_ADMIN)
    svc = AgentToolsService()

    q_courses = _chainable_query(scalar_return=5)
    q_open_cls = _chainable_query(scalar_return=3)
    q_ongoing_cls = _chainable_query(scalar_return=7)
    q_fill_rows = _chainable_query(
        all_return=[
            (15, 20),  # 75.0%
            (10, 25),  # 40.0% -> avg 57.5%
        ]
    )
    q_leads = _chainable_query(scalar_return=12)
    q_students = _chainable_query(scalar_return=140)
    q_guest_students = _chainable_query(scalar_return=35)

    db = MagicMock()
    db.query.side_effect = [
        q_courses,
        q_open_cls,
        q_ongoing_cls,
        q_fill_rows,
        q_leads,
        q_students,
        q_guest_students,
    ]

    res = svc.get_admin_operations_summary(db, admin)
    assert res == {
        "active_courses_count": 5,
        "open_classes_count": 3,
        "ongoing_classes_count": 7,
        "average_class_fill_rate_percent": 57.5,
        "new_leads_count": 12,
        "active_students_count": 140,
        "guest_students_count": 35,
    }

    for q_item in (
        q_courses,
        q_open_cls,
        q_ongoing_cls,
        q_fill_rows,
        q_leads,
        q_students,
        q_guest_students,
    ):
        assert ".deleted_at IS NULL" in _filter_sql_text(q_item)

    serialized_keys = " ".join(res.keys())
    for sensitive_word in ("email", "phone", "salary", "payroll", "amount", "revenue"):
        assert sensitive_word not in serialized_keys

    # Empty fill_rows -> 0.0
    db_zero = MagicMock()
    db_zero.query.side_effect = [
        _chainable_query(scalar_return=0),
        _chainable_query(scalar_return=0),
        _chainable_query(scalar_return=0),
        _chainable_query(all_return=[]),
        _chainable_query(scalar_return=0),
        _chainable_query(scalar_return=0),
        _chainable_query(scalar_return=0),
    ]
    res_zero = svc.get_admin_operations_summary(db_zero, admin)
    assert res_zero["average_class_fill_rate_percent"] == 0.0


def test_phase_c_endpoints_strict_rbac_and_happy_paths():
    student = _make_user(UserRole.STUDENT)
    guest_student = _make_user(UserRole.GUEST_STUDENT)
    teacher = _make_user(UserRole.TEACHER)
    ta = _make_user(UserRole.TA)
    office_admin = _make_user(UserRole.OFFICE_ADMIN)
    center_admin = _make_user(UserRole.CENTER_ADMIN)
    system_admin = _make_user(UserRole.SYSTEM_ADMIN)

    app.dependency_overrides[get_db] = lambda: MagicMock()

    # 1. Unauthenticated -> 401 on all 3 endpoints
    app.dependency_overrides[get_current_user_optional] = lambda: None
    for path in (
        "/chatbot/agent-tools/teacher/schedule",
        "/chatbot/agent-tools/teacher/pending-grading",
        "/chatbot/agent-tools/admin/operations-summary",
    ):
        resp = client.get(path)
        assert resp.status_code == 401

    # 2. student & guest_student -> 403 on all 3 Phase C endpoints
    for learner in (student, guest_student):
        app.dependency_overrides[get_current_user_optional] = lambda u=learner: u
        for path in (
            "/chatbot/agent-tools/teacher/schedule",
            "/chatbot/agent-tools/teacher/pending-grading",
            "/chatbot/agent-tools/admin/operations-summary",
        ):
            resp = client.get(path)
            assert resp.status_code == 403
            assert resp.json()["error"]["code"] == "AGENT_TOOL_FORBIDDEN_ROLE"

    # 3. teacher & ta -> 403 on admin endpoint, 200 on teacher endpoints
    for staff in (teacher, ta):
        app.dependency_overrides[get_current_user_optional] = lambda u=staff: u
        r_forbidden = client.get("/chatbot/agent-tools/admin/operations-summary")
        assert r_forbidden.status_code == 403
        assert r_forbidden.json()["error"]["code"] == "AGENT_TOOL_FORBIDDEN_ROLE"

        with (
            patch(
                "app.routers.chatbot.agent_tools_service.get_teacher_schedule",
                return_value={"date_from": "2026-12-14", "date_to": "2026-12-21", "total_sessions": 1, "sessions": []},
            ) as m_sched,
            patch(
                "app.routers.chatbot.agent_tools_service.get_teacher_pending_grading",
                return_value={"pending_count": 3, "pending_attempts": []},
            ) as m_grade,
        ):
            r_sched = client.get("/chatbot/agent-tools/teacher/schedule?date_from=2026-12-14&date_to=2026-12-21")
            assert r_sched.status_code == 200
            assert r_sched.json()["data"]["total_sessions"] == 1
            assert m_sched.call_args.kwargs["date_from"] == "2026-12-14"
            assert m_sched.call_args.kwargs["date_to"] == "2026-12-21"

            r_grade = client.get("/chatbot/agent-tools/teacher/pending-grading")
            assert r_grade.status_code == 200
            assert r_grade.json()["data"]["pending_count"] == 3
            m_grade.assert_called_once()

    # 4. office_admin, center_admin, system_admin -> 403 on teacher endpoints, 200 on admin endpoint
    for admin in (office_admin, center_admin, system_admin):
        app.dependency_overrides[get_current_user_optional] = lambda u=admin: u
        for forbidden_path in (
            "/chatbot/agent-tools/teacher/schedule",
            "/chatbot/agent-tools/teacher/pending-grading",
        ):
            r_forb = client.get(forbidden_path)
            assert r_forb.status_code == 403
            assert r_forb.json()["error"]["code"] == "AGENT_TOOL_FORBIDDEN_ROLE"

        with patch(
            "app.routers.chatbot.agent_tools_service.get_admin_operations_summary",
            return_value={
                "active_courses_count": 4,
                "open_classes_count": 2,
                "ongoing_classes_count": 6,
                "average_class_fill_rate_percent": 72.5,
                "new_leads_count": 9,
                "active_students_count": 120,
                "guest_students_count": 40,
            },
        ) as m_admin:
            r_ok = client.get("/chatbot/agent-tools/admin/operations-summary")
            assert r_ok.status_code == 200
            assert r_ok.json()["data"]["average_class_fill_rate_percent"] == 72.5
            m_admin.assert_called_once()

    # 5. Internal x-api-key + x-agent-user-id resolution for admin
    app.dependency_overrides[get_current_user_optional] = lambda: None
    db_internal = MagicMock()
    db_internal.query.return_value = _chainable_query(first_return=office_admin)
    app.dependency_overrides[get_db] = lambda: db_internal

    with (
        patch.object(app_config.settings, "CHATBOT_API_KEY", "test-internal-secret"),
        patch(
            "app.routers.chatbot.agent_tools_service.get_admin_operations_summary",
            return_value={"active_courses_count": 4, "new_leads_count": 9},
        ),
    ):
        headers = {"x-api-key": "test-internal-secret", "x-agent-user-id": str(office_admin.id)}
        r_internal = client.get("/chatbot/agent-tools/admin/operations-summary", headers=headers)
        assert r_internal.status_code == 200
        assert r_internal.json()["data"]["new_leads_count"] == 9
