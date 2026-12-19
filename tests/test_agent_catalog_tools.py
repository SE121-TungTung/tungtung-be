from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core import config as app_config
from app.core.database import get_db
from app.core.exceptions import APIException
from app.main import app
from app.models.academic import ClassStatus, CourseLevel, CourseStatus, CourseType
from app.models.user import UserRole
from app.routers.chatbot import _resolve_agent_student_user, _resolve_agent_user
from app.services.ai.agent_tools_service import (
    ACTIVE_COURSES_CACHE_KEY,
    OPEN_CLASSES_CACHE_KEY,
    AgentToolsService,
)

client = TestClient(app, base_url="http://testserver/api/v1")


@pytest.fixture(autouse=True)
def cleanup_overrides():
    yield
    app.dependency_overrides.clear()


def _make_course(
    name: str,
    level: CourseLevel,
    course_type: CourseType,
    fee: float,
    description: str = "",
):
    return SimpleNamespace(
        id=uuid4(),
        name=name,
        description=description,
        level=level,
        course_type=course_type,
        duration_hours=60,
        fee_amount=Decimal(str(fee)),
        currency="VND",
        status=CourseStatus.ACTIVE,
        deleted_at=None,
    )


def _make_class(
    name: str,
    course,
    *,
    is_online: bool = False,
    max_students: int = 20,
    current_students: int = 12,
    fee: float = 5500000.0,
    start: date = date(2026, 12, 20),
    end: date = date(2027, 2, 20),
):
    return SimpleNamespace(
        id=uuid4(),
        name=name,
        course_id=course.id,
        course=course,
        start_date=start,
        end_date=end,
        sessions_per_week=3,
        is_online=is_online,
        fee_amount=Decimal(str(fee)),
        max_students=max_students,
        current_students=current_students,
        status=ClassStatus.OPEN,
        deleted_at=None,
    )


def _chainable_query(all_return):
    q = MagicMock()
    q.filter.return_value = q
    q.join.return_value = q
    q.options.return_value = q
    q.group_by.return_value = q
    q.order_by.return_value = q
    q.all.return_value = all_return
    return q


@pytest.mark.asyncio
async def test_get_active_courses_catalog_filters_and_open_class_counts():
    c_ielts = _make_course(
        "IELTS Intensive 6.5+",
        CourseLevel.UPPER_INTERMEDIATE,
        CourseType.IELTS,
        8500000,
        description="Khóa luyện thi IELTS tăng tốc 4 kỹ năng.",
    )
    c_found = _make_course(
        "IELTS Foundation 3.5",
        CourseLevel.BEGINNER,
        CourseType.IELTS,
        4500000,
        description="Xây dựng nền tảng ngữ pháp và phát âm cơ bản.",
    )
    c_toeic = _make_course(
        "TOEIC 750+",
        CourseLevel.INTERMEDIATE,
        CourseType.TOEIC,
        5200000,
        description="Luyện giải đề TOEIC Listening & Reading.",
    )

    course_query = _chainable_query([c_ielts, c_found, c_toeic])
    counts_query = _chainable_query([(c_ielts.id, 2), (c_found.id, 1)])

    db = MagicMock()
    db.query.side_effect = [course_query, counts_query]

    svc = AgentToolsService()
    fake_redis = SimpleNamespace(redis_client=None)

    with patch("app.services.ai.agent_tools_service.redis_manager", fake_redis):
        res_all = await svc.get_active_courses_catalog(db)

        assert res_all["total_active_courses"] == 3
        assert res_all["matched_count"] == 3
        by_name = {c["name"]: c for c in res_all["courses"]}
        assert by_name["IELTS Intensive 6.5+"]["open_class_count"] == 2
        assert by_name["IELTS Foundation 3.5"]["open_class_count"] == 1
        assert by_name["TOEIC 750+"]["open_class_count"] == 0
        assert by_name["IELTS Intensive 6.5+"]["level"] == "upper_intermediate"
        assert by_name["IELTS Intensive 6.5+"]["course_type"] == "ielts"

        # Verify soft-delete and status filters were included in SQLAlchemy query
        course_filter_sql = " ".join(
            str(arg) for call in course_query.filter.call_args_list for arg in call.args
        )
        assert "courses.deleted_at IS NULL" in course_filter_sql
        assert "courses.status" in course_filter_sql

        counts_filter_sql = " ".join(
            str(arg) for call in counts_query.filter.call_args_list for arg in call.args
        )
        assert "classes.deleted_at IS NULL" in counts_filter_sql
        assert "classes.status" in counts_filter_sql

    # Test cache hit + filtering without hitting DB again
    cached_payload = {"items": res_all["courses"]}
    with patch(
        "app.services.ai.agent_tools_service._read_redis_json",
        new=AsyncMock(return_value=cached_payload),
    ) as mock_read:
        db_unused = MagicMock()
        res_level = await svc.get_active_courses_catalog(db_unused, level="BEGINNER")
        assert res_level["total_active_courses"] == 3
        assert res_level["matched_count"] == 1
        assert res_level["courses"][0]["name"] == "IELTS Foundation 3.5"

        res_type = await svc.get_active_courses_catalog(db_unused, course_type="toeic")
        assert res_type["matched_count"] == 1
        assert res_type["courses"][0]["name"] == "TOEIC 750+"

        res_kw = await svc.get_active_courses_catalog(db_unused, keyword="tăng tốc")
        assert res_kw["matched_count"] == 1
        assert res_kw["courses"][0]["name"] == "IELTS Intensive 6.5+"

        db_unused.query.assert_not_called()
        mock_read.assert_called_with(ACTIVE_COURSES_CACHE_KEY)


@pytest.mark.asyncio
async def test_get_open_classes_catalog_available_spots_and_filters():
    c_ielts = _make_course("IELTS Intensive 6.5+", CourseLevel.UPPER_INTERMEDIATE, CourseType.IELTS, 8500000)
    c_found = _make_course("IELTS Foundation 3.5", CourseLevel.BEGINNER, CourseType.IELTS, 4500000)

    cls_1 = _make_class(
        "IELTS-INT-01",
        c_ielts,
        is_online=False,
        max_students=20,
        current_students=14,
    )
    cls_2 = _make_class(
        "IELTS-FOUND-ONLINE",
        c_found,
        is_online=True,
        max_students=15,
        current_students=17,  # over capacity clamps available_spots to 0
    )

    class_query = _chainable_query([cls_1, cls_2])
    db = MagicMock()
    db.query.return_value = class_query

    svc = AgentToolsService()
    fake_redis = SimpleNamespace(redis_client=None)

    with patch("app.services.ai.agent_tools_service.redis_manager", fake_redis):
        res_all = await svc.get_open_classes_catalog(db)

        assert res_all["total_open_classes"] == 2
        assert res_all["matched_count"] == 2
        by_name = {c["name"]: c for c in res_all["classes"]}
        assert by_name["IELTS-INT-01"]["available_spots"] == 6
        assert by_name["IELTS-FOUND-ONLINE"]["available_spots"] == 0
        assert by_name["IELTS-FOUND-ONLINE"]["is_online"] is True

        filter_sql = " ".join(
            str(arg) for call in class_query.filter.call_args_list for arg in call.args
        )
        assert "classes.deleted_at IS NULL" in filter_sql
        assert "courses.deleted_at IS NULL" in filter_sql
        assert "classes.status" in filter_sql
        assert "courses.status" in filter_sql

    with patch(
        "app.services.ai.agent_tools_service._read_redis_json",
        new=AsyncMock(return_value={"items": res_all["classes"]}),
    ) as mock_read:
        db_unused = MagicMock()
        res_online = await svc.get_open_classes_catalog(db_unused, is_online=True)
        assert res_online["matched_count"] == 1
        assert res_online["classes"][0]["name"] == "IELTS-FOUND-ONLINE"

        res_course = await svc.get_open_classes_catalog(db_unused, course_id=str(c_ielts.id))
        assert res_course["matched_count"] == 1
        assert res_course["classes"][0]["name"] == "IELTS-INT-01"

        res_level = await svc.get_open_classes_catalog(db_unused, level="upper_intermediate")
        assert res_level["matched_count"] == 1
        assert res_level["classes"][0]["name"] == "IELTS-INT-01"

        res_kw = await svc.get_open_classes_catalog(db_unused, keyword="FOUND")
        assert res_kw["matched_count"] == 1
        assert res_kw["classes"][0]["name"] == "IELTS-FOUND-ONLINE"

        mock_read.assert_called_with(OPEN_CLASSES_CACHE_KEY)


def test_public_agent_tool_endpoints_enforce_api_key_and_return_catalog():
    app.dependency_overrides[get_db] = lambda: MagicMock()

    with patch.object(app_config.settings, "CHATBOT_API_KEY", "test-internal-secret"):
        # Missing x-api-key -> 403
        resp_missing = client.get("/chatbot/agent-tools/public/courses")
        assert resp_missing.status_code == 403

        # Wrong x-api-key -> 403
        resp_wrong = client.get(
            "/chatbot/agent-tools/public/open-classes",
            headers={"x-api-key": "wrong-key"},
        )
        assert resp_wrong.status_code == 403

        mock_courses_data = {
            "total_active_courses": 2,
            "matched_count": 1,
            "courses": [{"id": str(uuid4()), "name": "IELTS Intensive 6.5+"}],
        }
        mock_classes_data = {
            "total_open_classes": 1,
            "matched_count": 1,
            "classes": [{"id": str(uuid4()), "name": "IELTS-INT-01", "available_spots": 5}],
        }

        with patch(
            "app.routers.chatbot.agent_tools_service.get_active_courses_catalog",
            new=AsyncMock(return_value=mock_courses_data),
        ) as mock_courses_fn:
            resp_courses = client.get(
                "/chatbot/agent-tools/public/courses?level=upper_intermediate&course_type=ielts&keyword=Intensive",
                headers={"x-api-key": "test-internal-secret"},
            )
            assert resp_courses.status_code == 200
            body_courses = resp_courses.json()
            assert body_courses["data"]["matched_count"] == 1
            assert body_courses["data"]["courses"][0]["name"] == "IELTS Intensive 6.5+"
            mock_courses_fn.assert_awaited_once()

        with patch(
            "app.routers.chatbot.agent_tools_service.get_open_classes_catalog",
            new=AsyncMock(return_value=mock_classes_data),
        ) as mock_classes_fn:
            resp_classes = client.get(
                "/chatbot/agent-tools/public/open-classes?is_online=false&keyword=INT",
                headers={"x-api-key": "test-internal-secret"},
            )
            assert resp_classes.status_code == 200
            body_classes = resp_classes.json()
            assert body_classes["data"]["matched_count"] == 1
            assert body_classes["data"]["classes"][0]["name"] == "IELTS-INT-01"
            mock_classes_fn.assert_awaited_once()


def test_resolve_agent_user_role_scoping():
    teacher = SimpleNamespace(id=uuid4(), role=UserRole.TEACHER, deleted_at=None)
    student = SimpleNamespace(id=uuid4(), role=UserRole.STUDENT, deleted_at=None)
    req = SimpleNamespace(headers={})
    db = MagicMock()

    resolved_teacher = _resolve_agent_user(
        req, db, current_user_opt=teacher, allowed_roles={UserRole.TEACHER}
    )
    assert resolved_teacher is teacher

    with pytest.raises(APIException) as exc_info:
        _resolve_agent_student_user(req, db, current_user_opt=teacher)
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "AGENT_TOOL_FORBIDDEN_ROLE"

    resolved_student = _resolve_agent_student_user(req, db, current_user_opt=student)
    assert resolved_student is student
