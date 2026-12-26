"""Phase 3 unit tests: RBAC/IDOR, attempted-question deletion guard, ai_grading_enabled, time limit, and grading queue repo."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.exceptions import APIException
from app.models.test import (
    AIGradingStatus,
    AttemptStatus,
    QuestionType,
    SkillArea,
    TestStatus,
)
from app.models.user import UserRole
from app.repositories.test_repository import TestRepository
from app.schemas.test.test_attempt import QuestionSubmitItem, SubmitAttemptRequest
from app.schemas.test.test_create import (
    QuestionCreate,
    QuestionGroupCreate,
    TestSectionCreate,
    TestSectionPartCreate,
    TestUpdate,
)
from app.services.test.test import test_service
from app.services.test.test_attempt_service import attempt_service


def _make_query(first_val=None, all_val=None, count_val=0, scalar_val=None):
    q = MagicMock()
    q.filter.return_value = q
    q.join.return_value = q
    q.outerjoin.return_value = q
    q.options.return_value = q
    q.with_entities.return_value = q
    q.distinct.return_value = q
    q.order_by.return_value = q
    q.offset.return_value = q
    q.limit.return_value = q
    q.first.return_value = first_val
    q.all.return_value = [] if all_val is None else all_val
    q.count.return_value = count_val
    q.scalar.return_value = scalar_val
    return q


def test_assert_teacher_can_manage_test_rbac() -> None:
    repo = TestRepository()
    teacher_a = SimpleNamespace(id=uuid.uuid4(), role=UserRole.TEACHER)
    teacher_b = SimpleNamespace(id=uuid.uuid4(), role=UserRole.TEACHER)
    admin = SimpleNamespace(id=uuid.uuid4(), role=UserRole.CENTER_ADMIN)
    sys_admin = SimpleNamespace(id=uuid.uuid4(), role=UserRole.SYSTEM_ADMIN)
    class_id = uuid.uuid4()

    test_obj = SimpleNamespace(created_by=teacher_a.id, class_id=class_id)
    db = MagicMock()

    # Creator allowed
    repo.assert_teacher_can_manage_test(db, test_obj, teacher_a)
    # Admins allowed
    repo.assert_teacher_can_manage_test(db, test_obj, admin)
    repo.assert_teacher_can_manage_test(db, test_obj, sys_admin)

    # Assigned class teacher allowed
    with patch.object(repo, "get_managed_class_ids", return_value=[class_id]):
        repo.assert_teacher_can_manage_test(db, test_obj, teacher_b)

    # Unrelated teacher blocked with 403
    with patch.object(repo, "get_managed_class_ids", return_value=[]):
        with pytest.raises(APIException) as exc_info:
            repo.assert_teacher_can_manage_test(db, test_obj, teacher_b)
        assert exc_info.value.status_code == 403


def test_assert_student_can_access_test_rbac() -> None:
    repo = TestRepository()
    student = SimpleNamespace(id=uuid.uuid4(), role=UserRole.STUDENT)
    teacher = SimpleNamespace(id=uuid.uuid4(), role=UserRole.TEACHER)
    class_id = uuid.uuid4()
    db = MagicMock()

    # Draft blocked for student, allowed for teacher
    draft_test = SimpleNamespace(status=TestStatus.DRAFT, class_id=None)
    repo.assert_student_can_access_test(db, draft_test, teacher)
    with pytest.raises(APIException) as exc_draft:
        repo.assert_student_can_access_test(db, draft_test, student)
    assert exc_draft.value.status_code == 403

    # Published practice test allowed for any student
    practice_test = SimpleNamespace(status=TestStatus.PUBLISHED, class_id=None)
    repo.assert_student_can_access_test(db, practice_test, student)

    # Class test blocked if not enrolled, allowed if enrolled
    class_test = SimpleNamespace(status=TestStatus.PUBLISHED, class_id=class_id)
    with patch.object(repo, "get_student_enrolled_class_ids", return_value=[]):
        with pytest.raises(APIException) as exc_enroll:
            repo.assert_student_can_access_test(db, class_test, student, for_start=True)
        assert exc_enroll.value.status_code == 403

    with patch.object(repo, "get_student_enrolled_class_ids", return_value=[class_id]):
        repo.assert_student_can_access_test(db, class_test, student, for_start=True)


@pytest.mark.asyncio
async def test_update_test_blocks_deleting_attempted_questions() -> None:
    test_id = uuid.uuid4()
    existing_qid = uuid.uuid4()
    user_id = uuid.uuid4()

    mock_test = SimpleNamespace(
        id=test_id,
        status=TestStatus.PUBLISHED,
        questions=[SimpleNamespace(question_id=existing_qid, points=1.0)],
        sections=[],
        updated_by=None,
        total_points=1.0,
    )

    payload = TestUpdate(
        sections=[
            TestSectionCreate(
                name="Reading",
                order_number=1,
                skill_area=SkillArea.READING,
                parts=[
                    TestSectionPartCreate(
                        name="Part 1",
                        order_number=1,
                        question_groups=[
                            QuestionGroupCreate(
                                name="G1",
                                order_number=1,
                                question_type=QuestionType.SHORT_ANSWER,
                                questions=[
                                    QuestionCreate(
                                        id=None,  # replaced/removed existing_qid
                                        title="New Q",
                                        question_text="New question text",
                                        question_type=QuestionType.SHORT_ANSWER,
                                        skill_area=SkillArea.READING,
                                        points=1.0,
                                    )
                                ],
                            )
                        ],
                    )
                ],
            )
        ]
    )

    db = MagicMock()
    db.query.return_value = _make_query(first_val=(uuid.uuid4(),))

    with (
        patch.object(test_service, "_upload_test_files", new=AsyncMock(return_value={})),
        patch.object(test_service, "get_test_by_id", return_value=mock_test),
    ):
        with pytest.raises(APIException) as exc_info:
            await test_service.update_test(db, test_id, payload, user_id)
        assert exc_info.value.status_code == 400
        assert exc_info.value.code == "CANNOT_DELETE_ATTEMPTED_QUESTIONS"


@pytest.mark.asyncio
async def test_submit_attempt_skips_ai_when_disabled_on_class_test() -> None:
    user_id = uuid.uuid4()
    test_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    q_id = uuid.uuid4()

    mock_test = SimpleNamespace(
        id=test_id,
        class_id=uuid.uuid4(),
        ai_grading_enabled=False,
        passing_score=60.0,
        time_limit_minutes=60,
    )
    mock_attempt = SimpleNamespace(
        id=attempt_id,
        test_id=test_id,
        student_id=user_id,
        test=mock_test,
        status=AttemptStatus.IN_PROGRESS,
        started_at=datetime.now(timezone.utc) - timedelta(minutes=20),
        submitted_at=None,
        time_taken_seconds=None,
        total_score=0.0,
        percentage_score=0.0,
        band_score=None,
        ai_band_score=None,
        teacher_band_score=None,
        skill_bands=None,
        ai_grading_status=AIGradingStatus.NONE,
        ai_grading_error=None,
        ai_grading_progress=None,
        passed=None,
        graded_at=None,
        graded_by=None,
        ai_feedback=None,
        teacher_feedback=None,
    )
    qb = SimpleNamespace(
        id=q_id,
        question_type=QuestionType.WRITING_TASK_2,
        correct_answer=None,
    )

    db = MagicMock()
    db.query.side_effect = [
        _make_query(first_val=mock_attempt),  # attempt
        _make_query(all_val=[(qb, 10.0)]),  # questions_query
        _make_query(all_val=[]),  # existing_resps_map
    ]

    payload = SubmitAttemptRequest(
        responses=[QuestionSubmitItem(question_id=q_id, response_text="My essay about education.")]
    )

    with (
        patch("app.services.test.test_attempt_service.ai_grader_user_limiter.check_and_consume", new=AsyncMock()) as mock_limiter,
        patch("app.services.test.test_attempt_service.audit_service.log"),
        patch("app.services.test.test_attempt_service.recommendation_service.invalidate_student_recommendation_cache", new=AsyncMock()),
        patch.object(attempt_service, "_recompute_attempt_scores", return_value={"effective_band": None}),
    ):
        res = await attempt_service.submit_attempt(db, attempt_id, payload, user_id)

    mock_limiter.assert_not_awaited()
    assert res.status == "submitted"
    assert res.ai_grading_status == "none"


@pytest.mark.asyncio
async def test_submit_attempt_rejects_expired_class_exam() -> None:
    user_id = uuid.uuid4()
    test_id = uuid.uuid4()
    attempt_id = uuid.uuid4()

    mock_test = SimpleNamespace(
        id=test_id,
        class_id=uuid.uuid4(),
        ai_grading_enabled=True,
        passing_score=60.0,
        time_limit_minutes=30,
    )
    mock_attempt = SimpleNamespace(
        id=attempt_id,
        test_id=test_id,
        student_id=user_id,
        test=mock_test,
        status=AttemptStatus.IN_PROGRESS,
        started_at=datetime.now(timezone.utc) - timedelta(minutes=40),  # 10 min overtime > 5 min grace
        submitted_at=None,
        time_taken_seconds=None,
    )

    db = MagicMock()
    db.query.return_value = _make_query(first_val=mock_attempt)

    with pytest.raises(APIException) as exc_info:
        await attempt_service.submit_attempt(
            db, attempt_id, SubmitAttemptRequest(responses=[]), user_id
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "ATTEMPT_TIME_EXPIRED"
    assert mock_attempt.status == AttemptStatus.EXPIRED
    db.commit.assert_called_once()


def test_get_grading_queue_repository_shape() -> None:
    repo = TestRepository()
    att = SimpleNamespace(
        id=uuid.uuid4(),
        status=AttemptStatus.SUBMITTED,
        band_score=None,
        total_score=7.5,
        graded_by=None,
        started_at=datetime.now(timezone.utc) - timedelta(minutes=30),
        submitted_at=datetime.now(timezone.utc),
        graded_at=None,
    )
    test_obj = SimpleNamespace(
        id=uuid.uuid4(),
        title="IELTS Writing Mock 1",
        class_id=uuid.uuid4(),
    )
    student = SimpleNamespace(
        id=uuid.uuid4(),
        full_name="Nguyen Van A",
        email="student@tungtung.edu.vn",
    )

    q = _make_query(
        all_val=[(att, test_obj, student, "IELTS-65A")],
        count_val=1,
    )
    # Use specific side_effect for distinct filter option queries
    q_class = _make_query(all_val=[(test_obj.class_id, "IELTS-65A")])
    q_test = _make_query(all_val=[(test_obj.id, test_obj.title, test_obj.class_id)])
    q.with_entities.side_effect = [q_class, q_test]

    db = MagicMock()
    db.query.return_value = q

    res = repo.get_grading_queue(db, status="all", page=1, limit=20)
    assert set(res.keys()) == {"summary", "items", "total", "page", "limit", "filter_options"}
    assert res["summary"]["total"] == 2  # pending(1) + graded(1) from mock count_val=1
    assert len(res["items"]) == 1
    assert res["items"][0]["grading_mode"] == "pending"
    assert res["items"][0]["class_name"] == "IELTS-65A"
    assert res["filter_options"]["classes"][0]["name"] == "IELTS-65A"
