import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.models.test import SkillArea
from app.services.ai.recommendation_service import RecommendationService
from app.services.test.ai_grade import AIGradeService


def _make_mock_db_with_rows(rows):
    db = MagicMock()
    query = MagicMock()
    query.select_from.return_value = query
    query.join.return_value = query
    query.outerjoin.return_value = query
    query.filter.return_value = query
    query.order_by.return_value = query
    query.all.return_value = rows
    db.query.return_value = query
    return db


@pytest.mark.asyncio
async def test_get_today_unwraps_raw_and_wrapped_redis_cache():
    service = RecommendationService()
    student_id = uuid4()
    cached_payload = {
        "id": str(uuid4()),
        "student_id": str(student_id),
        "recommendation_type": "daily_practice",
        "learning_path": {
            "estimated_weeks": 8,
            "milestones": [{"month": 1, "target_band": 5.5, "target_cefr": "B2", "focus": "Writing"}],
            "narrative": "Keep practicing.",
        },
    }

    fake_redis = AsyncMock()
    # Case 1: raw cached dict (legacy format that previously broke router result.get("data", {}))
    fake_redis.get.return_value = json.dumps(cached_payload)
    db = MagicMock()

    with patch("app.services.ai.recommendation_service.redis_manager") as mock_rm:
        mock_rm.redis_client = fake_redis
        res = await service.get_today(db, student_id)
        assert "data" in res
        assert res["data"]["learning_path"]["milestones"][0]["month"] == 1

    # Case 2: already wrapped {"data": ...}
    fake_redis.get.return_value = json.dumps({"data": cached_payload})
    with patch("app.services.ai.recommendation_service.redis_manager") as mock_rm:
        mock_rm.redis_client = fake_redis
        res = await service.get_today(db, student_id)
        assert "data" in res
        assert res["data"]["learning_path"]["milestones"][0]["target_band"] == 5.5


@pytest.mark.asyncio
async def test_get_today_self_heals_stale_onboarding_cache_when_scores_exist():
    service = RecommendationService()
    student_id = uuid4()
    onboarding_cached = {
        "id": str(uuid4()),
        "student_id": str(student_id),
        "recommendation_type": "onboarding",
        "learning_path": {"estimated_weeks": 0, "milestones": [], "narrative": "Start test"},
    }
    fresh_log = SimpleNamespace(
        id=uuid4(),
        student_id=student_id,
        generated_at=datetime.now(timezone.utc),
        is_read=False,
        skill_scores={"writing": 1.33},
        attendance_rate=0.0,
        target_band=6.5,
        target_cefr="B2",
        predicted_band=0.0,
        predicted_cefr="A1",
        weakest_skill="writing",
        estimated_weeks=16,
        recommendation_type="daily_practice",
        recommendation_data={"title": "Luyện Viết"},
        learning_path={
            "estimated_weeks": 16,
            "milestones": [{"month": 1, "target_band": 2.5, "target_cefr": "A1", "focus": "Grammar"}],
            "narrative": "Recovered roadmap",
        },
    )

    fake_redis = AsyncMock()
    fake_redis.get.return_value = json.dumps(onboarding_cached)

    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    db.query.return_value.filter.return_value.delete.return_value = 1

    with (
        patch("app.services.ai.recommendation_service.redis_manager") as mock_rm,
        patch.object(service, "get_student_skill_scores", return_value={"writing": 1.33}),
        patch.object(service, "generate_recommendation", new=AsyncMock(return_value=fresh_log)) as mock_gen,
    ):
        mock_rm.redis_client = fake_redis
        res = await service.get_today(db, student_id)

        mock_gen.assert_awaited_once_with(db, student_id)
        fake_redis.delete.assert_awaited_once()
        fake_redis.setex.assert_awaited_once()
        assert res["data"]["recommendation_type"] == "daily_practice"
        assert res["data"]["predicted_band"] == 0.0  # preserved, not coerced to None
        assert res["data"]["attendance_rate"] == 0.0
        assert len(res["data"]["learning_path"]["milestones"]) == 1


@pytest.mark.asyncio
async def test_get_today_self_heals_stale_onboarding_db_log_when_scores_exist():
    service = RecommendationService()
    student_id = uuid4()
    stale_log = SimpleNamespace(
        id=uuid4(),
        student_id=student_id,
        generated_at=datetime.now(timezone.utc),
        is_read=False,
        skill_scores={},
        attendance_rate=0.0,
        target_band=6.5,
        target_cefr="B2",
        predicted_band=0.0,
        predicted_cefr="N/A",
        weakest_skill="unknown",
        estimated_weeks=0,
        recommendation_type="onboarding",
        recommendation_data={},
        learning_path={"estimated_weeks": 0, "milestones": [], "narrative": ""},
    )
    fresh_log = SimpleNamespace(
        id=uuid4(),
        student_id=student_id,
        generated_at=datetime.now(timezone.utc),
        is_read=False,
        skill_scores={"writing": 1.5},
        attendance_rate=80.0,
        target_band=6.5,
        target_cefr="B2",
        predicted_band=2.0,
        predicted_cefr="A1",
        weakest_skill="writing",
        estimated_weeks=16,
        recommendation_type="daily_practice",
        recommendation_data={"title": "Luyện Viết"},
        learning_path={
            "estimated_weeks": 16,
            "milestones": [{"month": 1, "target_band": 3.0, "target_cefr": "A2", "focus": "Basics"}],
            "narrative": "Fresh path",
        },
    )

    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.first.return_value = stale_log
    db.query.return_value.filter.return_value.delete.return_value = 1

    with (
        patch("app.services.ai.recommendation_service.redis_manager") as mock_rm,
        patch.object(service, "get_student_skill_scores", return_value={"writing": 1.5}),
        patch.object(service, "generate_recommendation", new=AsyncMock(return_value=fresh_log)) as mock_gen,
    ):
        mock_rm.redis_client = None
        res = await service.get_today(db, student_id)
        mock_gen.assert_awaited_once_with(db, student_id)
        assert res["data"]["learning_path"]["milestones"][0]["target_band"] == 3.0


def test_get_student_skill_scores_weights_writing_and_converts_auto_graded():
    service = RecommendationService()
    student_id = uuid4()
    now = datetime.now(timezone.utc)
    writing_attempt_id = uuid4()
    unscored_attempt_id = uuid4()
    reading_attempt_id = uuid4()

    rows = [
        # Writing Task 1 (3.0 pts, ai_band=1.0) & Task 2 (6.0 pts, ai_band=1.5) -> weighted = (3*1.0 + 6*1.5)/9 = 1.33
        SimpleNamespace(
            attempt_id=writing_attempt_id,
            submitted_at=now,
            attempt_band_score=None,
            skill_area=SkillArea.WRITING,
            teacher_band_score=None,
            ai_band_score=1.0,
            band_score=None,
            points_earned=0.0,
            auto_graded=False,
            max_points=3.0,
        ),
        SimpleNamespace(
            attempt_id=writing_attempt_id,
            submitted_at=now,
            attempt_band_score=None,
            skill_area=SkillArea.WRITING,
            teacher_band_score=None,
            ai_band_score=1.5,
            band_score=None,
            points_earned=0.0,
            auto_graded=False,
            max_points=6.0,
        ),
        # SUBMITTED manual writing attempt without AI/teacher score -> must be skipped
        SimpleNamespace(
            attempt_id=unscored_attempt_id,
            submitted_at=now,
            attempt_band_score=None,
            skill_area=SkillArea.WRITING,
            teacher_band_score=None,
            ai_band_score=None,
            band_score=None,
            points_earned=0.0,
            auto_graded=False,
            max_points=6.0,
        ),
        # Auto-graded Reading: 30/40 pts -> (30/40)*9 = 6.75 -> rounded to 7.0
        SimpleNamespace(
            attempt_id=reading_attempt_id,
            submitted_at=now,
            attempt_band_score=None,
            skill_area=SkillArea.READING,
            teacher_band_score=None,
            ai_band_score=None,
            band_score=None,
            points_earned=30.0,
            auto_graded=True,
            max_points=40.0,
        ),
    ]

    db = _make_mock_db_with_rows(rows)
    scores = service.get_student_skill_scores(db, student_id)
    assert scores["writing"] == 1.33
    assert scores["reading"] == 7.0


@pytest.mark.asyncio
async def test_ai_grade_writing_enriches_rule_fallback_without_changing_scores():
    svc = AIGradeService()
    question = SimpleNamespace(
        question_text="Describe the bar chart.",
        image_url="https://example.com/chart.png",
    )
    grader_response = {
        "overallScore": 1.0,
        "criteriaScores": {
            "taskResponse": 1.0,
            "coherenceCohesion": 1.0,
            "lexicalResource": 1.0,
            "grammaticalRange": 1.0,
        },
        "shortFeedback": {
            "taskResponse": "Bài quá ngắn.",
            "coherenceCohesion": "Chưa có liên kết.",
            "lexicalResource": "Thiếu từ vựng.",
            "grammaticalRange": "Thiếu cấu trúc câu.",
        },
        "detailedFeedback": "Fallback markdown",
        "corrections": [],
        "languageUpgrades": [],
        "upgradedVersion": None,
        "feedbackSource": "rule_fallback",
    }

    mock_http_resp = MagicMock()
    mock_http_resp.raise_for_status.return_value = None
    mock_http_resp.json.return_value = grader_response

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False
    mock_client.post.return_value = mock_http_resp

    gemini_enriched = {
        "shortFeedback": {
            "taskResponse": "Bài viết chỉ có 3 từ, chưa đáp ứng đề.",
            "coherenceCohesion": "Không có bố cục đoạn văn.",
            "lexicalResource": "Từ vựng quá hạn chế.",
            "grammaticalRange": "Chưa có câu hoàn chỉnh.",
        },
        "detailedFeedback": "### 1. Tổng quan\nPhân tích chi tiết từ Gemini.",
        "corrections": [],
        "languageUpgrades": [],
        "upgradedVersion": None,
    }

    with (
        patch("app.services.test.ai_grade.httpx.AsyncClient", return_value=mock_client),
        patch.object(svc, "_is_grader_healthy", new=AsyncMock(return_value=True)),
        patch("app.services.test.ai_grade.call_gemini_json", new=AsyncMock(return_value=gemini_enriched)),
    ):
        out = await svc.ai_grade_writing(question=question, task_type=1, answer="HiHi, so greate")

    raw = out["raw"]
    assert raw["overallScore"] == 1.0
    assert raw["criteriaScores"]["taskResponse"] == 1.0
    assert raw["feedbackSource"] == "gemini_enriched"
    assert "3 từ" in raw["shortFeedback"]["taskResponse"]
    assert "Gemini" in raw["detailedFeedback"]


@pytest.mark.asyncio
async def test_generate_recommendation_clamps_buggy_ai_prediction_for_placement_mixed():
    service = RecommendationService()
    student_id = uuid4()
    db = MagicMock()

    # Case 1: Placement test with skill_area="mixed" and NO skill_breakdown
    signals_no_breakdown = {
        "adaptive_quiz": {
            "estimated_band": 6.5,
            "theta": 0.1,
            "skill_area": "mixed",
            "skill_breakdown": None,
        },
        "mistakes": {"unresolved_count": 0, "top_skill": None},
        "flashcards": {"due_today": 0, "suggested_decks": []},
        "pronunciation": {"average_score": None, "weak_phonemes": []},
        "streak": {"current_streak": 0, "longest_streak": 0},
        "suggested_tests": [],
    }
    buggy_ai_resp = {
        "predicted_band": 1.5,
        "predicted_cefr": "A1",
        "weakest_skill": "unknown",
        "estimated_weeks": 20,
        "recommendation_type": "daily_practice",
        "recommendation_data": {"title": "Test", "tips": {}},
        "learning_path": {"estimated_weeks": 20, "milestones": [], "narrative": "x"},
    }

    with (
        patch.object(service, "get_student_skill_scores", return_value={}),
        patch.object(service, "get_student_enrollment_data", return_value={"attendance_rate": 0.0, "days_enrolled": 0}),
        patch.object(service, "get_student_target", return_value={"target_band": 7.5, "daily_study_minutes": 45}),
        patch.object(service, "get_recent_ai_feedback", return_value=[]),
        patch.object(service, "get_student_learning_signals", return_value=signals_no_breakdown),
        patch.object(service, "get_suggested_test_ids", return_value=[]),
        patch.object(service, "get_score_history", return_value=[]),
        patch.object(service, "get_days_since_last_activity", return_value=0),
        patch.object(service, "call_ai_service", new=AsyncMock(return_value=buggy_ai_resp)),
        patch.object(service, "get_rag_materials", new=AsyncMock(return_value=[])),
        patch.object(service, "get_suggested_course", return_value=None),
    ):
        log = await service.generate_recommendation(db, student_id)
        assert log.predicted_band == 6.5
        assert log.predicted_cefr == "B2"
        assert log.weakest_skill == "reading"

    # Case 2: Placement test WITH canonical skill_breakdown
    signals_with_breakdown = {
        "adaptive_quiz": {
            "estimated_band": 6.5,
            "theta": 0.1,
            "skill_area": "mixed",
            "skill_breakdown": {
                "reading": {"band": 7.0, "theta": 0.6},
                "listening": {"band": 6.0, "theta": -0.2},
            },
        },
        "mistakes": {"unresolved_count": 0, "top_skill": None},
        "flashcards": {"due_today": 0, "suggested_decks": []},
        "pronunciation": {"average_score": None, "weak_phonemes": []},
        "streak": {"current_streak": 0, "longest_streak": 0},
        "suggested_tests": [],
    }

    with (
        patch.object(service, "get_student_skill_scores", return_value={}),
        patch.object(service, "get_student_enrollment_data", return_value={"attendance_rate": 0.0, "days_enrolled": 0}),
        patch.object(service, "get_student_target", return_value={"target_band": 7.5, "daily_study_minutes": 45}),
        patch.object(service, "get_recent_ai_feedback", return_value=[]),
        patch.object(service, "get_student_learning_signals", return_value=signals_with_breakdown),
        patch.object(service, "get_suggested_test_ids", return_value=[]),
        patch.object(service, "get_score_history", return_value=[]),
        patch.object(service, "get_days_since_last_activity", return_value=0),
        patch.object(service, "call_ai_service", new=AsyncMock(return_value=buggy_ai_resp)),
        patch.object(service, "get_rag_materials", new=AsyncMock(return_value=[])),
        patch.object(service, "get_suggested_course", return_value=None),
    ):
        log2 = await service.generate_recommendation(db, student_id)
        assert log2.skill_scores == {"reading": 7.0, "listening": 6.0}
        assert log2.predicted_band == 6.5
        assert log2.predicted_cefr == "B2"
        assert log2.weakest_skill == "listening"


@pytest.mark.asyncio
async def test_get_today_self_heals_anomalous_band_in_redis_and_db():
    service = RecommendationService()
    student_id = uuid4()
    anomalous_payload = {
        "id": str(uuid4()),
        "student_id": str(student_id),
        "skill_scores": {"mixed": 6.5},
        "predicted_band": 1.5,
        "predicted_cefr": "A1",
        "recommendation_type": "daily_practice",
        "learning_path": {
            "estimated_weeks": 20,
            "milestones": [{"month": 1, "target_band": 2.0, "target_cefr": "A1", "focus": "Basics"}],
            "narrative": "Stale",
        },
    }
    fresh_log = SimpleNamespace(
        id=uuid4(),
        student_id=student_id,
        generated_at=datetime.now(timezone.utc),
        is_read=False,
        skill_scores={"mixed": 6.5},
        attendance_rate=0.0,
        target_band=7.5,
        target_cefr="C1",
        predicted_band=6.5,
        predicted_cefr="B2",
        weakest_skill="reading",
        estimated_weeks=8,
        recommendation_type="daily_practice",
        recommendation_data={"title": "Luyện Reading"},
        learning_path={
            "estimated_weeks": 8,
            "milestones": [{"month": 1, "target_band": 7.0, "target_cefr": "C1", "focus": "Reading"}],
            "narrative": "Recovered",
        },
    )

    # Redis hit with anomalous 1.5 vs 6.5
    fake_redis = AsyncMock()
    fake_redis.get.return_value = json.dumps(anomalous_payload)
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    db.query.return_value.filter.return_value.all.return_value = []

    with (
        patch("app.services.ai.recommendation_service.redis_manager") as mock_rm,
        patch.object(service, "generate_recommendation", new=AsyncMock(return_value=fresh_log)) as mock_gen,
    ):
        mock_rm.redis_client = fake_redis
        res = await service.get_today(db, student_id)
        mock_gen.assert_awaited_once_with(db, student_id)
        fake_redis.delete.assert_awaited_once()
        assert res["data"]["predicted_band"] == 6.5

    # DB hit with anomalous 1.5 vs 6.5 (no Redis)
    stale_db_log = SimpleNamespace(
        id=uuid4(),
        student_id=student_id,
        generated_at=datetime.now(timezone.utc),
        is_read=False,
        skill_scores={"mixed": 6.5},
        attendance_rate=0.0,
        target_band=7.5,
        target_cefr="C1",
        predicted_band=1.5,
        predicted_cefr="A1",
        weakest_skill="unknown",
        estimated_weeks=20,
        recommendation_type="daily_practice",
        recommendation_data={"title": "Stale"},
        learning_path={
            "estimated_weeks": 20,
            "milestones": [{"month": 1, "target_band": 2.0, "target_cefr": "A1", "focus": "Basics"}],
            "narrative": "Stale",
        },
    )
    db2 = MagicMock()
    db2.query.return_value.filter.return_value.order_by.return_value.first.return_value = stale_db_log
    db2.query.return_value.filter.return_value.all.return_value = []

    with (
        patch("app.services.ai.recommendation_service.redis_manager") as mock_rm,
        patch.object(service, "generate_recommendation", new=AsyncMock(return_value=fresh_log)) as mock_gen2,
    ):
        mock_rm.redis_client = None
        res2 = await service.get_today(db2, student_id)
        mock_gen2.assert_awaited_once_with(db2, student_id)
        assert res2["data"]["predicted_band"] == 6.5


def test_invalidate_student_recommendation_cache_sync_soft_deletes():
    service = RecommendationService()
    student_id = uuid4()
    row = SimpleNamespace(student_id=student_id, deleted_at=None)
    q = MagicMock()
    q.filter.return_value = q
    q.all.return_value = [row]
    db = MagicMock()
    db.query.return_value = q

    with patch("app.services.ai.recommendation_service.redis_manager") as mock_rm:
        mock_rm.redis_client = None
        service.invalidate_student_recommendation_cache_sync(db, student_id)
        assert row.deleted_at is not None
        assert isinstance(row.deleted_at, datetime)
        q.delete.assert_not_called()
        db.commit.assert_called_once()
