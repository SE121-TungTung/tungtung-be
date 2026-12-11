import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.exceptions import APIException
from app.core.rate_limit import (
    _memory_store,
    guest_chatbot_user_limiter,
    public_chatbot_ip_limiter,
)
from app.models.test import QuestionType, TestStatus
from app.models.user import UserRole, UserStatus
from app.services.pronunciation.pronunciation_service import pronunciation_rate_limiter
from app.services.system.user_service import user_service
from app.services.test.test import test_service
from app.services.test.test_attempt_service import attempt_service
from app.tasks.cleanup_guest import cleanup_guest_test_attempts


def _make_query_mock(first_return=None, update_return=2):
    q = MagicMock()
    q.filter.return_value = q
    q.options.return_value = q
    q.first.return_value = first_return
    q.update.return_value = update_return
    return q


@pytest.mark.asyncio
async def test_handle_dual_hook_rejects_existing_email():
    db = MagicMock()
    existing_user = SimpleNamespace(
        id=uuid4(),
        email="existing@example.com",
        role=UserRole.STUDENT,
    )

    with patch.object(user_service.repository, "get_by_email", return_value=existing_user):
        with pytest.raises(APIException) as exc_info:
            await user_service.handle_dual_hook(
                db=db,
                full_name="Nguyen Van A",
                email="Existing@Example.com",
                phone="0912345678",
                guest_session_id="sess-123",
                password="StrongPassword1!",
            )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "EMAIL_ALREADY_REGISTERED"
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_handle_dual_hook_creates_guest_student_and_claims_attempts():
    db = MagicMock()
    lead_query = _make_query_mock(first_return=None)
    db.query.return_value = lead_query

    created_user = SimpleNamespace(
        id=uuid4(),
        email="newguest@example.com",
        role=UserRole.GUEST_STUDENT,
        status=UserStatus.ACTIVE,
        must_change_password=False,
    )

    captured_user_data = {}

    def fake_create_user(_db, user_data, default_class_id=None):
        captured_user_data.update(user_data)
        return created_user

    with (
        patch.object(user_service.repository, "get_by_email", return_value=None),
        patch.object(user_service.repository, "create_user", side_effect=fake_create_user),
        patch.object(user_service, "claim_guest_attempts", return_value=1) as mock_claim,
    ):
        result = await user_service.handle_dual_hook(
            db=db,
            full_name="Tran Thi B",
            email="NewGuest@Example.com",
            phone="0987654321",
            guest_session_id="guest-sess-999",
            password="MySecretPassword8",
        )

    assert result is created_user
    assert captured_user_data["email"] == "newguest@example.com"
    assert captured_user_data["role"] == UserRole.GUEST_STUDENT
    assert captured_user_data["must_change_password"] is False
    db.add.assert_called_once()
    mock_claim.assert_called_once_with(
        db, created_user.id, "guest-sess-999", commit=False
    )
    db.commit.assert_called_once()


def test_get_public_test_for_guest_rejects_draft_or_class_test():
    db = MagicMock()
    db.query.return_value = _make_query_mock(first_return=None)

    with pytest.raises(APIException) as exc_info:
        test_service.get_public_test_for_guest(db=db, test_id=uuid4())

    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "TEST_NOT_FOUND"


def test_get_public_test_for_guest_allows_published_public_test():
    db = MagicMock()
    tid = uuid4()
    public_test = SimpleNamespace(id=tid, status=TestStatus.PUBLISHED, class_id=None)
    db.query.return_value = _make_query_mock(first_return=public_test)
    expected = SimpleNamespace(id=tid, title="Public Reading")

    with patch.object(test_service, "get_test_for_student", return_value=expected) as mock_get:
        res = test_service.get_public_test_for_guest(db=db, test_id=tid)

    assert res is expected
    mock_get.assert_called_once_with(db, tid)


def test_start_guest_attempt_rejects_non_public_test():
    db = MagicMock()
    db.query.return_value = _make_query_mock(first_return=None)

    with pytest.raises(HTTPException) as exc_info:
        attempt_service.start_guest_attempt(
            db=db, test_id=uuid4(), guest_session_id="guest-1"
        )

    assert exc_info.value.status_code == 404


def test_cleanup_guest_test_attempts_soft_deletes_without_import_error():
    db = MagicMock()
    query_mock = _make_query_mock(update_return=3)
    db.query.return_value = query_mock

    with patch("app.tasks.cleanup_guest.SessionLocal", return_value=db):
        res = cleanup_guest_test_attempts.run()

    assert res == {"deleted": 3}
    query_mock.delete.assert_not_called()
    query_mock.update.assert_called_once()
    update_payload = query_mock.update.call_args.args[0]
    assert "deleted_at" in update_payload
    db.commit.assert_called_once()
    db.close.assert_called_once()


@pytest.mark.asyncio
async def test_rate_limiters_enforce_ip_guest_and_guest_student_quotas():
    _memory_store.clear()
    fake_redis = SimpleNamespace(redis_client=None)

    with patch("app.core.rate_limit.redis_manager", fake_redis):
        # 1. Anonymous IP chatbot: 5/day
        ip_id = f"127.0.0.{uuid4().int % 200}"
        for _ in range(5):
            info = await public_chatbot_ip_limiter.check_and_consume(ip_id, role=None)
        assert info["remaining"] == 0
        with pytest.raises(APIException) as ip_exc:
            await public_chatbot_ip_limiter.check_and_consume(ip_id, role=None)
        assert ip_exc.value.status_code == 429

        # Rollback allows 1 more
        await public_chatbot_ip_limiter.rollback(ip_id)
        info_after_rb = await public_chatbot_ip_limiter.check_and_consume(ip_id, role=None)
        assert info_after_rb["used"] == 5

        # 2. Both GUEST and GUEST_STUDENT get 10/day on chatbot & pronunciation
        for role in (UserRole.GUEST, UserRole.GUEST_STUDENT):
            uid_chat = uuid4()
            for _ in range(10):
                await guest_chatbot_user_limiter.check_and_consume(uid_chat, role=role)
            with pytest.raises(APIException) as chat_exc:
                await guest_chatbot_user_limiter.check_and_consume(uid_chat, role=role)
            assert chat_exc.value.status_code == 429

            uid_pron = uuid4()
            for _ in range(10):
                await pronunciation_rate_limiter.check_and_consume(uid_pron, role=role)
            with pytest.raises(APIException) as pron_exc:
                await pronunciation_rate_limiter.check_and_consume(uid_pron, role=role)
            assert pron_exc.value.status_code == 429


def test_freemium_masking_strips_writing_and_speaking_details_only():
    qb_writing = SimpleNamespace(
        question_text="Write an essay",
        question_type=QuestionType.WRITING_TASK_2,
        skill_area="writing",
        options=None,
        correct_answer=None,
        explanation=None,
        extra_metadata=None,
        image_url=None,
        audio_url=None,
    )
    resp_writing = SimpleNamespace(
        question_id=uuid4(),
        question=qb_writing,
        response_text="My essay content",
        response_data={
            "word_count": 260,
            "corrections": [{"original": "a", "corrected": "b"}],
            "upgraded_version": "Band 8+ essay",
            "short_feedback": {"Task Response": "Good"},
        },
        audio_response_url=None,
        is_correct=None,
        auto_graded=True,
        points_earned=6.5,
        ai_points_earned=6.5,
        ai_band_score=6.5,
        ai_rubric_scores={"task_response": 6.5, "coherence_cohesion": 6.5},
        ai_feedback="Detailed secret markdown feedback",
        teacher_points_earned=None,
        teacher_band_score=None,
        teacher_rubric_scores=None,
        teacher_feedback=None,
        time_spent_seconds=1200,
        flagged_for_review=False,
    )

    masked = attempt_service._map_response_to_result_schema(
        resp=resp_writing,
        max_points=9.0,
        tq=None,
        can_reveal_answers=True,
        mask_freemium_details=True,
    )
    assert masked.ai_band_score == 6.5
    assert masked.ai_rubric_scores == {"task_response": 6.5, "coherence_cohesion": 6.5}
    assert masked.ai_feedback is None
    assert masked.response_data["word_count"] == 260
    assert masked.response_data["freemium_locked"] is True
    assert "corrections" not in masked.response_data
    assert "upgraded_version" not in masked.response_data
    assert "short_feedback" not in masked.response_data

    unmasked = attempt_service._map_response_to_result_schema(
        resp=resp_writing,
        max_points=9.0,
        tq=None,
        can_reveal_answers=True,
        mask_freemium_details=False,
    )
    assert unmasked.ai_feedback == "Detailed secret markdown feedback"
    assert "corrections" in unmasked.response_data
    assert "upgraded_version" in unmasked.response_data


def test_user_repository_create_user_supports_optional_default_class_id():
    from app.repositories.user import user_repository

    db = MagicMock()
    created = user_repository.create_user(
        db,
        {
            "email": "guest_repo@example.com",
            "first_name": "Guest",
            "last_name": "Repo",
            "password_hash": "hashed",
            "role": UserRole.GUEST_STUDENT,
            "status": UserStatus.ACTIVE,
        },
    )
    assert created.email == "guest_repo@example.com"
    assert created.role == UserRole.GUEST_STUDENT
    db.add.assert_called_once()
    db.flush.assert_called_once()
    db.refresh.assert_called_once()


def test_all_objective_question_types_are_auto_gradable():
    objective_types = (
        QuestionType.MULTIPLE_CHOICE,
        QuestionType.TRUE_FALSE_NOT_GIVEN,
        QuestionType.YES_NO_NOT_GIVEN,
        QuestionType.MATCHING_HEADINGS,
        QuestionType.MATCHING_INFORMATION,
        QuestionType.MATCHING_FEATURES,
        QuestionType.SENTENCE_COMPLETION,
        QuestionType.SUMMARY_COMPLETION,
        QuestionType.NOTE_COMPLETION,
        QuestionType.SHORT_ANSWER,
        QuestionType.DIAGRAM_LABELING,
    )
    for q_type in objective_types:
        assert QuestionType.is_auto_gradable(q_type) is True, f"{q_type} should be auto_gradable"

    subjective_types = (
        QuestionType.WRITING_TASK_1,
        QuestionType.WRITING_TASK_2,
        QuestionType.SPEAKING_PART_1,
        QuestionType.SPEAKING_PART_2,
        QuestionType.SPEAKING_PART_3,
    )
    for q_type in subjective_types:
        assert QuestionType.is_auto_gradable(q_type) is False, f"{q_type} should not be auto_gradable"


def test_dual_hook_request_optional_phone_and_password_policy():
    from pydantic import ValidationError
    from app.schemas.system.token import DualHookRequest

    # Valid with no phone and strong password
    ok = DualHookRequest(
        full_name="Nguyen Van A",
        email="valid@example.com",
        phone="",
        guest_session_id="sess-1",
        password="Password1",
    )
    assert ok.phone is None

    # Weak password (no uppercase / no digit) rejected
    with pytest.raises(ValidationError):
        DualHookRequest(
            full_name="Nguyen Van A",
            email="valid@example.com",
            phone=None,
            guest_session_id="sess-1",
            password="lowercaseonly",
        )

    # Invalid phone rejected when provided
    with pytest.raises(ValidationError):
        DualHookRequest(
            full_name="Nguyen Van A",
            email="valid@example.com",
            phone="12345",
            guest_session_id="sess-1",
            password="Password1",
        )


def test_claim_guest_attempts_increments_attempt_number_to_avoid_collision():
    db = MagicMock()
    user_id = uuid4()
    test_a = uuid4()
    test_b = uuid4()

    guest_attempts = [
        SimpleNamespace(test_id=test_a, student_id=None, attempt_number=1),
        SimpleNamespace(test_id=test_a, student_id=None, attempt_number=1),
        SimpleNamespace(test_id=test_b, student_id=None, attempt_number=1),
    ]

    guest_query = MagicMock()
    guest_query.filter.return_value = guest_query
    guest_query.order_by.return_value = guest_query
    guest_query.all.return_value = guest_attempts

    max_query = MagicMock()
    max_query.filter.return_value = max_query
    max_query.group_by.return_value = max_query
    max_query.all.return_value = [(test_a, 1)]

    db.query.side_effect = [guest_query, max_query]

    claimed = user_service.claim_guest_attempts(
        db=db,
        user_id=user_id,
        guest_session_id="guest-sess-collide",
        commit=False,
    )

    assert claimed == 3
    assert guest_attempts[0].student_id == user_id
    assert guest_attempts[0].attempt_number == 2
    assert guest_attempts[1].student_id == user_id
    assert guest_attempts[1].attempt_number == 3
    assert guest_attempts[2].student_id == user_id
    assert guest_attempts[2].attempt_number == 1
    db.flush.assert_called_once()
    db.commit.assert_not_called()
