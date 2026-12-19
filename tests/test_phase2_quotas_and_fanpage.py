"""Phase 2 (SCRUM-122) unit & API tests: All-role quotas, public/guest history, Shared Center Fanpage, and Lead batch user_id."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.exceptions import APIException
from app.core.rate_limit import (
    ADAPTIVE_QUIZ_DAILY_LIMIT_BY_ROLE,
    FLASHCARD_MAX_DECKS_BY_ROLE,
    RateLimiter,
    _memory_store,
    ai_grader_user_limiter,
    chatbot_user_limiter,
    flashcard_ai_generate_limiter,
    flashcard_ai_insight_limiter,
    flashcard_ai_quiz_limiter,
    flashcard_review_guest_limiter,
    guest_ai_grader_ip_limiter,
    guest_chatbot_user_limiter,
    public_chatbot_ip_limiter,
)
from app.dependencies import get_current_active_user, get_current_user, get_current_user_optional
from app.main import app
from app.models.message import ChatRoom, Message, MessageRecipient, MessageType
from app.models.test import AttemptStatus, QuestionType
from app.models.user import UserRole, UserStatus
from app.schemas.flashcard.flashcard import FlashcardDeckCreate
from app.schemas.message.message import MessageCreate
from app.schemas.test.test_attempt import QuestionSubmitItem, SubmitAttemptRequest
from app.services.adaptive_quiz.adaptive_quiz_service import AdaptiveQuizService
from app.services.flashcard.flashcard_service import flashcard_deck_service
from app.services.message import center_support_service
from app.services.message.conversation_service import message_conversation_service
from app.services.message.sender_service import message_sender_service
from app.services.test.test_attempt_service import attempt_service

client = TestClient(app, base_url="http://testserver/api/v1")


@pytest.fixture(autouse=True)
def reset_state():
    _memory_store.clear()
    yield
    app.dependency_overrides.clear()
    _memory_store.clear()


def _make_user(role: UserRole = UserRole.STUDENT, email: str = "user@example.com"):
    return SimpleNamespace(
        id=uuid4(),
        email=email,
        first_name="Test",
        last_name="User",
        full_name="Test User",
        avatar_url=None,
        role=role,
        status=UserStatus.ACTIVE,
    )


def _mock_query(first_val=None, all_val=None, scalar_val=0):
    q = MagicMock()
    q.filter.return_value = q
    q.join.return_value = q
    q.outerjoin.return_value = q
    q.options.return_value = q
    q.order_by.return_value = q
    q.offset.return_value = q
    q.limit.return_value = q
    q.first.return_value = first_val
    q.all.return_value = all_val if all_val is not None else []
    q.scalar.return_value = scalar_val
    q.count.return_value = scalar_val
    return q


# ---------------------------------------------------------------------------
# 1. RateLimiter.get_usage() + reset_in_seconds & backwards alias
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rate_limiter_get_usage_returns_reset_in_seconds_memory_and_redis():
    assert guest_chatbot_user_limiter is chatbot_user_limiter

    limiter = RateLimiter(
        resource="unit_test_res",
        role_limits={UserRole.STUDENT: 5},
        default_limit=5,
        period_seconds=3600,
    )
    uid = uuid4()

    # Memory mode: unused -> None; consumed -> positive int
    fake_redis_none = SimpleNamespace(redis_client=None)
    with patch("app.core.rate_limit.redis_manager", fake_redis_none):
        empty_usage = await limiter.get_usage(uid, UserRole.STUDENT)
        assert empty_usage == {
            "used": 0,
            "limit": 5,
            "remaining": 5,
            "reset_in_seconds": None,
        }

        await limiter.check_and_consume(uid, UserRole.STUDENT)
        used_usage = await limiter.get_usage(uid, UserRole.STUDENT)
        assert used_usage["used"] == 1
        assert used_usage["limit"] == 5
        assert used_usage["remaining"] == 4
        assert isinstance(used_usage["reset_in_seconds"], int)
        assert 1 <= used_usage["reset_in_seconds"] <= 3600

        # Expired memory entry resets cleanly
        key = limiter.get_cache_key(uid)
        _memory_store[key] = (3, 1.0)
        expired_usage = await limiter.get_usage(uid, UserRole.STUDENT)
        assert expired_usage["used"] == 0
        assert expired_usage["reset_in_seconds"] is None

    # Redis mode: count > 0 fetches ttl; count == 0 returns None
    mock_client = MagicMock()
    mock_client.get = AsyncMock(side_effect=[b"2", None])
    mock_client.ttl = AsyncMock(return_value=1800)
    with patch("app.core.rate_limit.redis_manager", SimpleNamespace(redis_client=mock_client)):
        redis_used = await limiter.get_usage(uid, UserRole.STUDENT)
        assert redis_used == {
            "used": 2,
            "limit": 5,
            "remaining": 3,
            "reset_in_seconds": 1800,
        }
        redis_zero = await limiter.get_usage(uid, UserRole.STUDENT)
        assert redis_zero["reset_in_seconds"] is None


# ---------------------------------------------------------------------------
# 2. All-Role Quotas: Chatbot, AI Grader, Flashcard & Adaptive Quiz
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chatbot_quotas_enforced_for_all_roles_and_rollback():
    fake_redis = SimpleNamespace(redis_client=None)
    student = _make_user(UserRole.STUDENT)
    teacher = _make_user(UserRole.TEACHER)

    app.dependency_overrides[get_current_user] = lambda: student
    app.dependency_overrides[get_current_user_optional] = lambda: student

    with (
        patch("app.core.rate_limit.redis_manager", fake_redis),
        patch("app.routers.chatbot.chatbot_service.ask_bot", new=AsyncMock(return_value={"reply": "ok"})),
        patch("app.routers.public.chatbot_service.ask_bot", new=AsyncMock(return_value={"reply": "ok"})),
    ):
        # Student limit is 50/day across /chatbot/ask and /public/chatbot/ask
        key = chatbot_user_limiter.get_cache_key(student.id)
        _memory_store[key] = (49, 9999999999.0)

        res_ok = client.post("/chatbot/ask", json={"message": "hello"})
        assert res_ok.status_code == 200

        res_429 = client.post("/public/chatbot/ask", json={"message": "hello again"})
        assert res_429.status_code == 429
        assert res_429.json()["error"]["code"] == "QUOTA_EXCEEDED"

        # Teacher limit is 100/day, not blocked at 50
        app.dependency_overrides[get_current_user] = lambda: teacher
        _memory_store[chatbot_user_limiter.get_cache_key(teacher.id)] = (50, 9999999999.0)
        res_teacher = client.post("/chatbot/ask", json={"message": "teacher q"})
        assert res_teacher.status_code == 200

    # Rollback when chatbot_service raises
    with (
        patch("app.core.rate_limit.redis_manager", fake_redis),
        patch("app.routers.chatbot.chatbot_service.ask_bot", new=AsyncMock(side_effect=RuntimeError("AI down"))),
    ):
        before = (await chatbot_user_limiter.get_usage(teacher.id, UserRole.TEACHER))["used"]
        res_err = client.post("/chatbot/ask", json={"message": "boom"})
        assert res_err.status_code == 500
        after = (await chatbot_user_limiter.get_usage(teacher.id, UserRole.TEACHER))["used"]
        assert after == before


@pytest.mark.asyncio
async def test_submit_attempt_enforces_ai_grader_quota_and_rolls_back_on_all_errors():
    fake_redis = SimpleNamespace(redis_client=None)
    student = _make_user(UserRole.STUDENT)
    q_writing_id = uuid4()
    test_id = uuid4()
    attempt_id = uuid4()

    attempt_obj = SimpleNamespace(
        id=attempt_id,
        test_id=test_id,
        student_id=student.id,
        status=AttemptStatus.IN_PROGRESS,
        started_at=datetime.now(timezone.utc),
        submitted_at=None,
        time_taken_seconds=None,
        total_score=None,
        percentage_score=None,
        band_score=None,
        passed=None,
        graded_at=None,
        graded_by=None,
        ai_feedback=None,
        teacher_feedback=None,
    )
    qb_writing = SimpleNamespace(
        id=q_writing_id,
        question_type=QuestionType.WRITING_TASK_2,
        correct_answer=None,
    )

    def _build_db():
        db = MagicMock()
        q_attempt = _mock_query(first_val=attempt_obj)
        q_questions = _mock_query(all_val=[(qb_writing, 9.0)])
        q_existing_resp = _mock_query(first_val=None)
        q_user_role = _mock_query(scalar_val=UserRole.STUDENT)
        db.query.side_effect = [q_attempt, q_questions, q_existing_resp, q_user_role]
        return db

    payload = SubmitAttemptRequest(
        responses=[QuestionSubmitItem(question_id=q_writing_id, response_text="Sample IELTS essay.")]
    )

    with patch("app.core.rate_limit.redis_manager", fake_redis):
        # 1. All AI tasks fail -> quota rolled back
        attempt_obj.status = AttemptStatus.IN_PROGRESS
        with (
            patch(
                "app.services.test.test_attempt_service.ai_grade_service.ai_grade_writing",
                new=AsyncMock(side_effect=RuntimeError("Gemini outage")),
            ),
            patch("app.services.test.test_attempt_service.audit_service.log"),
        ):
            await attempt_service.submit_attempt(_build_db(), attempt_id, payload, student.id)
        usage_after_fail = await ai_grader_user_limiter.get_usage(student.id, UserRole.STUDENT)
        assert usage_after_fail["used"] == 0

        # 2. Successful AI grading consumes 1 unit
        attempt_obj.status = AttemptStatus.IN_PROGRESS
        with (
            patch(
                "app.services.test.test_attempt_service.ai_grade_service.ai_grade_writing",
                new=AsyncMock(return_value={"raw": {"overallScore": 7.0, "criteriaScores": {}}}),
            ),
            patch("app.services.test.test_attempt_service.audit_service.log"),
        ):
            await attempt_service.submit_attempt(_build_db(), attempt_id, payload, student.id)
        usage_after_ok = await ai_grader_user_limiter.get_usage(student.id, UserRole.STUDENT)
        assert usage_after_ok["used"] == 1

        # 3. Exhausted quota -> 429 BEFORE executing AI grading
        _memory_store[ai_grader_user_limiter.get_cache_key(student.id)] = (20, 9999999999.0)
        attempt_obj.status = AttemptStatus.IN_PROGRESS
        mock_ai = AsyncMock()
        with patch("app.services.test.test_attempt_service.ai_grade_service.ai_grade_writing", new=mock_ai):
            with pytest.raises(APIException) as exc:
                await attempt_service.submit_attempt(_build_db(), attempt_id, payload, student.id)
        assert exc.value.status_code == 429
        mock_ai.assert_not_awaited()


@pytest.mark.asyncio
async def test_flashcard_quotas_and_deck_limits():
    fake_redis = SimpleNamespace(redis_client=None)
    guest_student = _make_user(UserRole.GUEST_STUDENT)
    student = _make_user(UserRole.STUDENT)
    deck_id = uuid4()
    card_id = uuid4()
    deck_obj = SimpleNamespace(id=deck_id, created_by=guest_student.id, is_public=True, level="intermediate", topic_tag="ielts")
    card_obj = SimpleNamespace(id=card_id, deck_id=deck_id, word="resilient")

    with patch("app.core.rate_limit.redis_manager", fake_redis):
        # A. create_deck enforces FLASHCARD_MAX_DECKS_BY_ROLE
        db_mock = MagicMock()
        with patch("app.services.flashcard.flashcard_service.flashcard_deck_repo.count_by_user", return_value=FLASHCARD_MAX_DECKS_BY_ROLE[UserRole.GUEST_STUDENT]):
            with pytest.raises(APIException) as deck_exc:
                await flashcard_deck_service.create_deck(
                    db_mock,
                    user_id=guest_student.id,
                    payload=FlashcardDeckCreate(title="Deck 3"),
                    user_role=UserRole.GUEST_STUDENT,
                )
            assert deck_exc.value.status_code == 403
            assert deck_exc.value.code == "FLASHCARD_DECK_LIMIT_REACHED"

        # B. Router endpoints: ai/study-quiz (use_ai=False skips quota; use_ai=True consumes & rolls back)
        app.dependency_overrides[get_db] = lambda: db_mock
        app.dependency_overrides[get_current_active_user] = lambda: guest_student

        with (
            patch("app.routers.flashcard.flashcard_deck_service.get_detail", new=AsyncMock(return_value=deck_obj)),
            patch("app.routers.flashcard.flashcard_card_service.get_cards", new=AsyncMock(return_value=([card_obj], 1))),
            patch(
                "app.routers.flashcard.flashcard_ai_service.generate_study_quiz",
                new=AsyncMock(return_value=("smart_local", [])),
            ),
        ):
            res_local = client.post(
                f"/flashcard-decks/{deck_id}/ai/study-quiz",
                json={"question_count": 5, "use_ai": False},
            )
            assert res_local.status_code == 200
            assert (await flashcard_ai_quiz_limiter.get_usage(guest_student.id, UserRole.GUEST_STUDENT))["used"] == 0

            for _ in range(3):
                res_ai = client.post(
                    f"/flashcard-decks/{deck_id}/ai/study-quiz",
                    json={"question_count": 5, "use_ai": True},
                )
                assert res_ai.status_code == 200
            res_ai_429 = client.post(
                f"/flashcard-decks/{deck_id}/ai/study-quiz",
                json={"question_count": 5, "use_ai": True},
            )
            assert res_ai_429.status_code == 429

        # C. ai/generate and ai-insight limits
        with patch(
            "app.routers.flashcard.flashcard_card_service.ai_suggest",
            new=AsyncMock(return_value=[]),
        ):
            for _ in range(3):
                assert client.post(
                    f"/flashcard-decks/{deck_id}/ai/generate",
                    json={"mode": "enrich", "words": ["resilient"], "max_items": 5},
                ).status_code == 200
            assert client.post(
                f"/flashcard-decks/{deck_id}/ai/generate",
                json={"mode": "enrich", "words": ["resilient"], "max_items": 5},
            ).status_code == 429

        with (
            patch("app.routers.flashcard.flashcard_card_repo.get_by_id", return_value=card_obj),
            patch("app.routers.flashcard.flashcard_deck_service.get_detail", new=AsyncMock(return_value=deck_obj)),
            patch(
                "app.routers.flashcard.flashcard_ai_service.generate_card_insight",
                new=AsyncMock(return_value={
                    "card_id": card_id,
                    "word": "resilient",
                    "memory_tip_vi": "Mẹo",
                    "synonyms": [],
                    "collocations": ["resilient economy"],
                    "source": "smart_local",
                }),
            ),
        ):
            for _ in range(5):
                assert client.post(f"/flashcards/{card_id}/ai-insight").status_code == 200
            assert client.post(f"/flashcards/{card_id}/ai-insight").status_code == 429

        # D. FSRS review: guest limited at 30/day; student unlimited
        now = datetime.now(timezone.utc)
        review_obj = SimpleNamespace(
            card_id=card_id,
            state="review",
            stability=1.0,
            difficulty=5.0,
            retrievability=0.9,
            repetition_count=1,
            lapses=0,
            due_date=now,
            last_rating="good",
        )
        with (
            patch("app.routers.flashcard.flashcard_review_service.submit_review", new=AsyncMock(return_value=review_obj)),
            patch("app.routers.flashcard.daily_goal_repo.increment_flashcards"),
        ):
            _memory_store[flashcard_review_guest_limiter.get_cache_key(guest_student.id)] = (30, 9999999999.0)
            res_rev_guest = client.post("/flashcards/reviews", json={"card_id": str(card_id), "rating": 3})
            assert res_rev_guest.status_code == 429

            app.dependency_overrides[get_current_active_user] = lambda: student
            _memory_store[flashcard_review_guest_limiter.get_cache_key(student.id)] = (50, 9999999999.0)
            res_rev_student = client.post("/flashcards/reviews", json={"card_id": str(card_id), "rating": 3})
            assert res_rev_student.status_code == 201

        # E. Rollback on exception for ai/generate and ai-insight
        app.dependency_overrides[get_current_active_user] = lambda: student
        with patch(
            "app.routers.flashcard.flashcard_card_service.ai_suggest",
            new=AsyncMock(side_effect=RuntimeError("AI fail")),
        ):
            with pytest.raises(RuntimeError):
                client.post(
                    f"/flashcard-decks/{deck_id}/ai/generate",
                    json={"mode": "enrich", "words": ["resilient"], "max_items": 5},
                )
            assert (await flashcard_ai_generate_limiter.get_usage(student.id, UserRole.STUDENT))["used"] == 0

        with (
            patch("app.routers.flashcard.flashcard_card_repo.get_by_id", return_value=card_obj),
            patch("app.routers.flashcard.flashcard_deck_service.get_detail", new=AsyncMock(return_value=deck_obj)),
            patch(
                "app.routers.flashcard.flashcard_ai_service.generate_card_insight",
                new=AsyncMock(side_effect=RuntimeError("AI fail")),
            ),
        ):
            with pytest.raises(RuntimeError):
                client.post(f"/flashcards/{card_id}/ai-insight")
            assert (await flashcard_ai_insight_limiter.get_usage(student.id, UserRole.STUDENT))["used"] == 0


def test_adaptive_quiz_enforces_all_role_daily_limits():
    service = AdaptiveQuizService()
    db = MagicMock()

    guest_student = _make_user(UserRole.GUEST_STUDENT)
    student = _make_user(UserRole.STUDENT)
    teacher = _make_user(UserRole.TEACHER)

    with patch.object(service.session_repo, "count_today_sessions", return_value=ADAPTIVE_QUIZ_DAILY_LIMIT_BY_ROLE[UserRole.GUEST_STUDENT]):
        with pytest.raises(APIException) as guest_exc:
            service.start_session(db, guest_student, "reading")
        assert guest_exc.value.status_code == 429
        assert guest_exc.value.code == "GUEST_SESSION_LIMIT_EXCEEDED"

    with patch.object(service.session_repo, "count_today_sessions", return_value=ADAPTIVE_QUIZ_DAILY_LIMIT_BY_ROLE[UserRole.STUDENT]):
        with pytest.raises(APIException) as stu_exc:
            service.start_session(db, student, "reading")
        assert stu_exc.value.status_code == 429
        assert stu_exc.value.code == "ADAPTIVE_QUIZ_LIMIT_EXCEEDED"

    with patch.object(service.session_repo, "count_today_sessions", return_value=ADAPTIVE_QUIZ_DAILY_LIMIT_BY_ROLE[UserRole.TEACHER]):
        with pytest.raises(APIException) as tea_exc:
            service.start_session(db, teacher, "listening")
        assert tea_exc.value.status_code == 429
        assert tea_exc.value.code == "ADAPTIVE_QUIZ_LIMIT_EXCEEDED"


# ---------------------------------------------------------------------------
# 3. Public Quota, Guest History & All-Role /users/me/quotas
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_public_quota_and_guest_history_endpoints():
    fake_redis = SimpleNamespace(redis_client=None)
    db = MagicMock()
    app.dependency_overrides[get_db] = lambda: db

    now = datetime.now(timezone.utc)
    attempt_in_prog = SimpleNamespace(
        id=uuid4(),
        test_id=uuid4(),
        status=AttemptStatus.IN_PROGRESS,
        total_score=None,
        band_score=None,
        started_at=now,
        submitted_at=None,
        time_taken_seconds=None,
    )
    attempt_done = SimpleNamespace(
        id=uuid4(),
        test_id=uuid4(),
        status=AttemptStatus.GRADED,
        total_score=32.0,
        band_score=7.5,
        started_at=now,
        submitted_at=now,
        time_taken_seconds=1800,
    )

    with patch("app.core.rate_limit.redis_manager", fake_redis):
        await public_chatbot_ip_limiter.check_and_consume("testclient")
        await guest_ai_grader_ip_limiter.check_and_consume("testclient")

        with patch.object(
            attempt_service,
            "get_guest_quota_session_summary",
            return_value={
                "attempts_count": 2,
                "in_progress_attempt": {"id": str(attempt_in_prog.id), "status": "in_progress"},
                "recent_attempts": [
                    {"id": str(attempt_in_prog.id), "status": "in_progress"},
                    {"id": str(attempt_done.id), "status": "graded", "score": 32.0, "band_score": 7.5},
                ],
            },
        ):
            res = client.get("/public/quota", params={"guest_session_id": "gs-123"})
            assert res.status_code == 200
            body = res.json()["data"]
            assert body["chatbot"]["used"] == 1
            assert body["chatbot"]["limit"] == 5
            assert body["chatbot"]["remaining"] == 4
            assert body["chatbot"]["reset_in_seconds"] is not None
            assert body["ai_grader"]["used"] == 1
            assert body["ai_grader"]["limit"] == 10
            assert body["guest_session"]["attempts_count"] == 2
            # Non-consuming check
            res2 = client.get("/public/quota")
            assert res2.status_code == 200
            assert res2.json()["data"]["chatbot"]["used"] == 1

    # Test GET /tests/attempts/guest/history
    q_attempts = _mock_query(
        all_val=[
            (attempt_done, "IELTS Reading Test 1", 60),
        ]
    )
    q_sections = _mock_query(all_val=[(attempt_done.test_id, "reading")])
    db.query.side_effect = [q_attempts, q_sections]

    hist_res = client.get("/tests/attempts/guest/history", params={"guest_session_id": "gs-123"})
    assert hist_res.status_code == 200
    items = hist_res.json()["data"]
    assert len(items) == 1
    assert items[0]["test_title"] == "IELTS Reading Test 1"
    assert items[0]["skill"] == "reading"
    assert items[0]["score"] == 32.0
    assert items[0]["band_score"] == 7.5
    assert items[0]["time_taken_seconds"] == 1800


@pytest.mark.asyncio
async def test_users_me_quotas_for_all_roles():
    fake_redis = SimpleNamespace(redis_client=None)
    db = MagicMock()
    app.dependency_overrides[get_db] = lambda: db

    expected_limits = {
        UserRole.GUEST_STUDENT: {
            "is_freemium": True,
            "chatbot": 10,
            "ai_grader": 10,
            "flashcard_ai_generate": 3,
            "flashcard_ai_quiz": 3,
            "flashcard_ai_insight": 5,
            "flashcard_reviews_unlimited": False,
            "flashcard_decks": 2,
            "adaptive_quiz": 3,
        },
        UserRole.STUDENT: {
            "is_freemium": False,
            "chatbot": 50,
            "ai_grader": 20,
            "flashcard_ai_generate": 20,
            "flashcard_ai_quiz": 20,
            "flashcard_ai_insight": 30,
            "flashcard_reviews_unlimited": True,
            "flashcard_decks": 50,
            "adaptive_quiz": 10,
        },
        UserRole.TEACHER: {
            "is_freemium": False,
            "chatbot": 100,
            "ai_grader": 50,
            "flashcard_ai_generate": 50,
            "flashcard_ai_quiz": 50,
            "flashcard_ai_insight": 50,
            "flashcard_reviews_unlimited": True,
            "flashcard_decks": 100,
            "adaptive_quiz": 20,
        },
        UserRole.CENTER_ADMIN: {
            "is_freemium": False,
            "chatbot": 300,
            "ai_grader": 100,
            "flashcard_ai_generate": 100,
            "flashcard_ai_quiz": 100,
            "flashcard_ai_insight": 100,
            "flashcard_reviews_unlimited": True,
            "flashcard_decks": 200,
            "adaptive_quiz": 50,
        },
    }

    with (
        patch("app.core.rate_limit.redis_manager", fake_redis),
        patch("app.services.system.quota_service.flashcard_deck_repo.count_by_user", return_value=1),
        patch("app.services.system.quota_service._adaptive_session_repo.count_today_sessions", return_value=1),
    ):
        for role, exp in expected_limits.items():
            user = _make_user(role)
            app.dependency_overrides[get_current_active_user] = lambda u=user: u
            res = client.get("/users/me/quotas")
            assert res.status_code == 200
            data = res.json()["data"]
            assert data["role"] == role.value
            assert data["is_freemium"] is exp["is_freemium"]
            assert data["chatbot"]["limit"] == exp["chatbot"]
            assert data["ai_grader"]["limit"] == exp["ai_grader"]
            assert data["flashcard_ai_generate"]["limit"] == exp["flashcard_ai_generate"]
            assert data["flashcard_ai_quiz"]["limit"] == exp["flashcard_ai_quiz"]
            assert data["flashcard_ai_insight"]["limit"] == exp["flashcard_ai_insight"]
            assert data["flashcard_reviews"]["unlimited"] is exp["flashcard_reviews_unlimited"]
            assert data["flashcard_decks"]["used"] == 1
            assert data["flashcard_decks"]["limit"] == exp["flashcard_decks"]
            assert data["adaptive_quiz"]["used"] == 1
            assert data["adaptive_quiz"]["limit"] == exp["adaptive_quiz"]
            assert data["adaptive_quiz"]["reset_in_seconds"] >= 1


# ---------------------------------------------------------------------------
# 4. Shared Center Fanpage Chat + Auto-Welcome + System Config + Lead user_id
# ---------------------------------------------------------------------------


def test_center_support_auto_welcome_idempotent_and_guest_restriction():
    center_user = _make_user(UserRole.OFFICE_ADMIN, email="support@tungtung.edu.vn")
    center_user.first_name = "Trung tâm Anh ngữ"
    center_user.last_name = "TungTung"
    guest_student = _make_user(UserRole.GUEST_STUDENT, email="guest@example.com")
    teacher = _make_user(UserRole.TEACHER, email="teacher@example.com")

    # First call creates room and inserts welcome message
    db1 = MagicMock()
    room_id = uuid4()
    created_room = SimpleNamespace(
        id=room_id,
        room_type=MessageType.DIRECT,
        participant1_id=min(center_user.id, guest_student.id, key=str),
        participant2_id=max(center_user.id, guest_student.id, key=str),
        last_message_at=datetime.now(timezone.utc),
    )

    def _refresh_new_room(obj):
        if isinstance(obj, ChatRoom) and obj.id is None:
            obj.id = room_id
            obj.last_message_at = created_room.last_message_at

    def _flush_assign_ids():
        for call in db1.add.call_args_list:
            obj = call.args[0]
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            if isinstance(obj, ChatRoom):
                obj.id = room_id
            if isinstance(obj, Message) and getattr(obj, "created_at", None) is None:
                obj.created_at = datetime.now(timezone.utc)

    db1.flush.side_effect = _flush_assign_ids
    db1.refresh.side_effect = _refresh_new_room
    q_no_room = _mock_query(first_val=None)
    q_last_msg = _mock_query(
        first_val=SimpleNamespace(id=uuid4(), content="Xin chào!", created_at=datetime.now(timezone.utc))
    )
    q_unread = _mock_query(scalar_val=1)
    db1.query.side_effect = [q_no_room, q_last_msg, q_unread]

    with (
        patch("app.services.message.center_support_service.get_center_support_user", return_value=center_user),
        patch(
            "app.services.message.center_support_service.get_welcome_config",
            return_value={"enabled": True, "message": "Xin chào!"},
        ),
    ):
        conv1 = center_support_service.get_or_create_center_conversation(db1, guest_student.id)

    assert conv1["is_center_support"] is True
    assert conv1["room_id"] == room_id
    added_types = [type(c.args[0]) for c in db1.add.call_args_list]
    assert added_types.count(ChatRoom) == 1
    assert added_types.count(Message) == 1
    assert added_types.count(MessageRecipient) == 2

    # Second call finds existing room and does NOT insert duplicate welcome message
    db2 = MagicMock()
    q_existing_room = _mock_query(first_val=created_room)
    q_last_msg2 = _mock_query(
        first_val=SimpleNamespace(id=uuid4(), content="Xin chào!", created_at=datetime.now(timezone.utc))
    )
    q_unread2 = _mock_query(scalar_val=1)
    db2.query.side_effect = [q_existing_room, q_last_msg2, q_unread2]

    with patch("app.services.message.center_support_service.get_center_support_user", return_value=center_user):
        conv2 = center_support_service.get_or_create_center_conversation(db2, guest_student.id)
    assert conv2["room_id"] == room_id
    db2.add.assert_not_called()

    # Guest restriction: allowed with center_user, 403 with teacher
    with patch("app.services.message.center_support_service.get_center_support_user", return_value=center_user):
        center_support_service.assert_guest_messaging_allowed(db2, guest_student, target_user_id=center_user.id)
        with pytest.raises(APIException) as forbidden_exc:
            center_support_service.assert_guest_messaging_allowed(db2, guest_student, target_user_id=teacher.id)
        assert forbidden_exc.value.status_code == 403
        assert forbidden_exc.value.code == "GUEST_MESSAGING_CENTER_ONLY"


@pytest.mark.asyncio
async def test_admin_replies_as_center_and_learner_history_strips_acted_by():
    center_user = _make_user(UserRole.OFFICE_ADMIN, email="support@tungtung.edu.vn")
    center_user.first_name = "Trung tâm Anh ngữ"
    center_user.last_name = "TungTung"
    admin_user = _make_user(UserRole.CENTER_ADMIN, email="admin@tungtung.edu.vn")
    admin_user.first_name = "Admin"
    admin_user.last_name = "Center"
    learner = _make_user(UserRole.GUEST_STUDENT, email="learner@example.com")

    room_id = uuid4()
    center_room = SimpleNamespace(
        id=room_id,
        room_type=MessageType.DIRECT,
        participant1_id=min(center_user.id, learner.id, key=str),
        participant2_id=max(center_user.id, learner.id, key=str),
        last_message_at=None,
    )

    now = datetime.now(timezone.utc)
    msg_id = uuid4()
    saved_msg = SimpleNamespace(
        id=msg_id,
        sender_id=center_user.id,
        acted_by_user_id=admin_user.id,
        chat_room_id=room_id,
        sender=center_user,
        acted_by=admin_user,
        chat_room=center_room,
        message_type=MessageType.DIRECT,
        content="Chào em, trung tâm hỗ trợ nhé!",
        attachments=[],
        priority="normal",
        status="sent",
        created_at=now,
        updated_at=now,
    )

    db = MagicMock()
    db.query.side_effect = [
        _mock_query(first_val=center_room),  # find room
        _mock_query(first_val=saved_msg),    # reload new_message
        _mock_query(all_val=[(admin_user.id,)]),  # active admins query
    ]

    mock_ws = MagicMock()
    mock_ws.active_connections = {learner.id: {"c1": object()}, admin_user.id: {"c2": object()}}
    mock_ws.lock = AsyncMock()
    mock_ws.lock.__aenter__ = AsyncMock(return_value=None)
    mock_ws.lock.__aexit__ = AsyncMock(return_value=None)
    mock_ws.send_to_user = AsyncMock()

    captured_creates = []
    with (
        patch("app.services.infra.websocket.websocket_manager", mock_ws),
        patch("app.services.message.sender_service.get_center_support_user", return_value=center_user),
        patch.object(
            message_sender_service.message_repo,
            "create",
            side_effect=lambda _db, obj_in: (captured_creates.append(obj_in) or SimpleNamespace(id=msg_id, created_at=now)),
        ),
        patch.object(message_sender_service.recipient_repo, "create"),
    ):
        resp = await message_sender_service.handle_new_message(
            db=db,
            sender_id=admin_user.id,
            message_data=MessageCreate(room_id=room_id, content="Chào em, trung tâm hỗ trợ nhé!", as_center=True),
            current_user=admin_user,
        )

    assert captured_creates[0]["sender_id"] == center_user.id
    assert captured_creates[0]["acted_by_user_id"] == admin_user.id
    assert resp.sender_id == center_user.id
    assert resp.acted_by_user_id == admin_user.id

    # Learner WS payload must NOT contain acted_by_user_id; Admin WS payload MUST contain it
    ws_calls = {call.args[0]: call.args[1] for call in mock_ws.send_to_user.await_args_list}
    assert "acted_by_user_id" not in ws_calls[learner.id]
    assert ws_calls[admin_user.id]["acted_by_user_id"] == str(admin_user.id)

    # Learner get_chat_history strips acted_by and acted_by_user_id; Admin sees them
    for viewer, expect_acted in ((learner, False), (admin_user, True)):
        hist_db = MagicMock()
        hist_db.query.side_effect = [
            _mock_query(first_val=center_room),
            _mock_query(first_val=None),  # ChatRoomMember
            _mock_query(all_val=[saved_msg], scalar_val=1),
        ]
        with (
            patch("app.services.message.conversation_service.get_center_support_user", return_value=center_user),
            patch("app.services.message.conversation_service.recipient_repo.get_statuses_for_user", return_value={}),
        ):
            hist = await message_conversation_service.get_chat_history(
                hist_db,
                room_id=room_id,
                current_user_id=viewer.id,
                current_user_role=viewer.role,
            )
        assert len(hist.data) == 1
        if expect_acted:
            assert hist.data[0].acted_by_user_id == admin_user.id
            assert hist.data[0].acted_by is not None
        else:
            assert hist.data[0].acted_by_user_id is None
            assert hist.data[0].acted_by is None


def test_system_center_welcome_config_rbac():
    db = MagicMock()
    app.dependency_overrides[get_db] = lambda: db

    office_admin = _make_user(UserRole.OFFICE_ADMIN)
    center_admin = _make_user(UserRole.CENTER_ADMIN)

    app.dependency_overrides[get_current_active_user] = lambda: office_admin
    with patch("app.routers.system_config.get_welcome_config", return_value={"enabled": True, "message": "Hi"}):
        assert client.get("/system/center-welcome-message").status_code == 200

    res_forbidden = client.put(
        "/system/center-welcome-message",
        json={"enabled": False, "message": "Updated"},
    )
    assert res_forbidden.status_code == 403

    app.dependency_overrides[get_current_active_user] = lambda: center_admin
    with patch(
        "app.routers.system_config.update_welcome_config",
        return_value={"enabled": False, "message": "Updated"},
    ):
        res_ok = client.put(
            "/system/center-welcome-message",
            json={"enabled": False, "message": "Updated"},
        )
        assert res_ok.status_code == 200
        assert res_ok.json()["data"] == {"enabled": False, "message": "Updated"}


def test_get_leads_batch_resolves_user_id_without_n_plus_one():
    admin = _make_user(UserRole.CENTER_ADMIN)
    app.dependency_overrides[get_current_active_user] = lambda: admin

    uid1 = uuid4()
    uid2 = uuid4()
    now = datetime.now(timezone.utc)
    leads = [
        SimpleNamespace(
            id=uuid4(),
            user_id=uid1,
            full_name="Lead With ID",
            email="hasid@example.com",
            phone="0901",
            source="self_register",
            status="new",
            target_band="6.5",
            notes=None,
            created_at=now,
            updated_at=now,
        ),
        SimpleNamespace(
            id=uuid4(),
            user_id=None,
            full_name="Lead Matched Email",
            email="Matched@Example.com",
            phone="0902",
            source="homepage_form",
            status="new",
            target_band="7.0",
            notes=None,
            created_at=now,
            updated_at=now,
        ),
        SimpleNamespace(
            id=uuid4(),
            user_id=None,
            full_name="Lead Unmatched",
            email="stranger@example.com",
            phone="0903",
            source="homepage_form",
            status="new",
            target_band=None,
            notes=None,
            created_at=now,
            updated_at=now,
        ),
    ]

    db = MagicMock()
    q_leads = _mock_query(all_val=leads, scalar_val=3)
    q_batch_users = _mock_query(all_val=[("matched@example.com", uid2)])
    db.query.side_effect = [q_leads, q_batch_users]
    app.dependency_overrides[get_db] = lambda: db

    res = client.get("/leads")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data[0]["user_id"] == str(uid1)
    assert data[1]["user_id"] == str(uid2)
    assert data[2]["user_id"] is None
    # Exactly 2 db.query calls total (1 for Lead, 1 batch IN query for User) -> zero N+1!
    assert db.query.call_count == 2
