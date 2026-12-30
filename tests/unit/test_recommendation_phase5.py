"""Unit tests for Cluster B Phase 5: Redis Circuit Breaker, fast httpx timeouts,
local 6-signal fallback, 6-signal payload forwarding, and soft-delete cache invalidation.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest

from app.core.exceptions import APIException
from app.services.ai.recommendation_circuit_breaker import (
    AI_CONNECT_TIMEOUT,
    AI_READ_TIMEOUT,
    RecommendationCircuitBreaker,
    build_httpx_timeout,
)
from app.services.ai.recommendation_service import RecommendationService


def test_build_httpx_timeout_is_fast_bounded():
    timeout = build_httpx_timeout()
    assert timeout.connect == AI_CONNECT_TIMEOUT == 3.0
    assert timeout.read == AI_READ_TIMEOUT == 12.0


def test_circuit_breaker_redis_trip_and_reset():
    cb = RecommendationCircuitBreaker(failure_threshold=2, open_seconds=60)
    fake_redis = MagicMock()
    store = {}

    async def fake_get(key):
        return store.get(key)

    async def fake_setex(key, ttl, val):
        store[key] = val
        return True

    async def fake_incr(key):
        val = int(store.get(key, 0)) + 1
        store[key] = str(val)
        return val

    async def fake_expire(key, ttl):
        return True

    async def fake_delete(*keys):
        for k in keys:
            store.pop(k, None)
        return 1

    async def fake_ttl(key):
        return 45 if key in store else -2

    fake_redis.get = AsyncMock(side_effect=fake_get)
    fake_redis.setex = AsyncMock(side_effect=fake_setex)
    fake_redis.incr = AsyncMock(side_effect=fake_incr)
    fake_redis.expire = AsyncMock(side_effect=fake_expire)
    fake_redis.delete = AsyncMock(side_effect=fake_delete)
    fake_redis.ttl = AsyncMock(side_effect=fake_ttl)

    with patch("app.services.ai.recommendation_circuit_breaker.redis_manager") as rm:
        rm.redis_client = fake_redis

        assert asyncio.run(cb.is_open()) is False
        # 1st non-immediate failure keeps circuit closed
        assert asyncio.run(cb.record_failure(trip_immediately=False)) is False
        assert asyncio.run(cb.is_open()) is False
        # 2nd failure trips circuit open
        assert asyncio.run(cb.record_failure(trip_immediately=False)) is True
        assert asyncio.run(cb.is_open()) is True
        status = asyncio.run(cb.get_status())
        assert status["is_open"] is True
        assert status["backend"] == "redis"
        assert status["open_seconds_remaining"] == 45

        # Success resets circuit
        asyncio.run(cb.record_success())
        assert asyncio.run(cb.is_open()) is False

        # Immediate trip (timeout / connect error)
        assert asyncio.run(cb.record_failure(trip_immediately=True)) is True
        assert asyncio.run(cb.is_open()) is True


def test_circuit_breaker_memory_fallback_when_redis_down():
    cb = RecommendationCircuitBreaker(failure_threshold=2, open_seconds=60)
    cb.reset_memory_state()

    with patch("app.services.ai.recommendation_circuit_breaker.redis_manager") as rm:
        rm.redis_client = None
        assert asyncio.run(cb.is_open()) is False
        assert asyncio.run(cb.record_failure(trip_immediately=False)) is False
        assert asyncio.run(cb.record_failure(trip_immediately=False)) is True
        assert asyncio.run(cb.is_open()) is True
        st = asyncio.run(cb.get_status())
        assert st["backend"] == "memory"
        assert st["is_open"] is True
        asyncio.run(cb.record_success())
        assert asyncio.run(cb.is_open()) is False

    # Redis raises exceptions -> gracefully falls back to memory
    broken_redis = MagicMock()
    broken_redis.get = AsyncMock(side_effect=RuntimeError("redis offline"))
    broken_redis.setex = AsyncMock(side_effect=RuntimeError("redis offline"))
    broken_redis.delete = AsyncMock(side_effect=RuntimeError("redis offline"))
    broken_redis.ttl = AsyncMock(side_effect=RuntimeError("redis offline"))
    with patch("app.services.ai.recommendation_circuit_breaker.redis_manager") as rm:
        rm.redis_client = broken_redis
        assert asyncio.run(cb.record_failure(trip_immediately=True)) is True
        assert asyncio.run(cb.is_open()) is True
        st2 = asyncio.run(cb.get_status())
        assert st2["backend"] == "memory"
        asyncio.run(cb.record_success())
        assert asyncio.run(cb.is_open()) is False


def test_call_ai_service_short_circuits_and_trips():
    svc = RecommendationService()
    cb = RecommendationCircuitBreaker(failure_threshold=2, open_seconds=60)
    cb.reset_memory_state()

    with (
        patch("app.services.ai.recommendation_service.recommendation_cb", cb),
        patch("app.services.ai.recommendation_service.settings") as st,
        patch("app.services.ai.recommendation_circuit_breaker.redis_manager") as rm,
    ):
        rm.redis_client = None
        st.RECOMMENDATION_SERVICE_URL = "http://fake-rec.local"

        # Timeout trips immediately
        timeout_client = MagicMock()
        timeout_client.__aenter__ = AsyncMock(return_value=timeout_client)
        timeout_client.__aexit__ = AsyncMock(return_value=False)
        timeout_client.post = AsyncMock(side_effect=httpx.ReadTimeout("slow"))

        with patch("app.services.ai.recommendation_service.httpx.AsyncClient", return_value=timeout_client):
            with pytest.raises(APIException) as exc1:
                asyncio.run(svc.call_ai_service({"student_id": "s1"}))
            assert exc1.value.code == "AI_SERVICE_TIMEOUT"

        # Circuit is now OPEN -> short-circuits with ZERO httpx calls
        with patch("app.services.ai.recommendation_service.httpx.AsyncClient") as client_cls:
            with pytest.raises(APIException) as exc2:
                asyncio.run(svc.call_ai_service({"student_id": "s1"}))
            assert exc2.value.code == "AI_CIRCUIT_OPEN"
            client_cls.assert_not_called()

        # Reset and test 200 success path
        cb.reset_memory_state()
        ok_resp = MagicMock()
        ok_resp.raise_for_status.return_value = None
        ok_resp.json.return_value = {"predicted_band": 6.0}
        ok_client = MagicMock()
        ok_client.__aenter__ = AsyncMock(return_value=ok_client)
        ok_client.__aexit__ = AsyncMock(return_value=False)
        ok_client.post = AsyncMock(return_value=ok_resp)

        with patch("app.services.ai.recommendation_service.httpx.AsyncClient", return_value=ok_client):
            out = asyncio.run(svc.call_ai_service({"student_id": "s1"}))
            assert out["predicted_band"] == 6.0

        # Connect error trips immediately
        conn_client = MagicMock()
        conn_client.__aenter__ = AsyncMock(return_value=conn_client)
        conn_client.__aexit__ = AsyncMock(return_value=False)
        conn_client.post = AsyncMock(side_effect=httpx.ConnectError("down"))
        with patch("app.services.ai.recommendation_service.httpx.AsyncClient", return_value=conn_client):
            with pytest.raises(APIException) as exc3:
                asyncio.run(svc.call_ai_service({"student_id": "s1"}))
            assert exc3.value.code == "AI_SERVICE_UNREACHABLE"
            assert asyncio.run(cb.is_open()) is True

        # 500 error increments failure count
        cb.reset_memory_state()
        err_resp = httpx.Response(500, request=httpx.Request("POST", "http://fake-rec.local/recommend"))
        err_client = MagicMock()
        err_client.__aenter__ = AsyncMock(return_value=err_client)
        err_client.__aexit__ = AsyncMock(return_value=False)
        err_client.post = AsyncMock(return_value=err_resp)
        with patch("app.services.ai.recommendation_service.httpx.AsyncClient", return_value=err_client):
            with pytest.raises(APIException) as exc4:
                asyncio.run(svc.call_ai_service({"student_id": "s1"}))
            assert exc4.value.code == "AI_SERVICE_ERROR"


def test_generate_recommendation_forwards_6_signals_and_falls_back():
    svc = RecommendationService()
    db = MagicMock()
    student_id = uuid4()
    captured = {}

    async def fake_call_ai(payload):
        captured["payload"] = payload
        raise APIException(status_code=503, code="AI_CIRCUIT_OPEN", message="circuit open")

    signals = {
        "adaptive_quiz": {"estimated_band": 5.5, "theta": -0.1, "skill_area": "reading"},
        "mistakes": {"unresolved_count": 3, "top_skill": "reading"},
        "flashcards": {"due_today": 5, "suggested_decks": []},
        "pronunciation": {"average_score": 80, "weak_phonemes": []},
        "streak": {"current_streak": 4, "longest_streak": 10},
        "suggested_tests": [],
    }

    with (
        patch.object(svc, "get_student_skill_scores", return_value={"reading": 5.5}),
        patch.object(svc, "get_student_enrollment_data", return_value={"attendance_rate": 90.0, "days_enrolled": 30}),
        patch.object(svc, "get_student_target", return_value={"target_band": 6.5, "daily_study_minutes": 45}),
        patch.object(svc, "get_recent_ai_feedback", return_value=[]),
        patch.object(svc, "get_student_learning_signals", return_value=signals),
        patch.object(svc, "get_suggested_test_ids", return_value=[]),
        patch.object(svc, "get_score_history", return_value=[]),
        patch.object(svc, "get_days_since_last_activity", return_value=1),
        patch.object(svc, "call_ai_service", side_effect=fake_call_ai),
        patch.object(svc, "get_rag_materials", new=AsyncMock(return_value=[])),
        patch.object(svc, "get_suggested_course", return_value=None),
    ):
        log = asyncio.run(svc.generate_recommendation(db, student_id))
        assert captured["payload"]["learning_signals"]["adaptive_quiz"] == signals["adaptive_quiz"]
        assert captured["payload"]["learning_signals"]["attendance"] == {"attendance_rate": 90.0}
        assert log.predicted_band == 5.5
        assert "signals" in log.recommendation_data
        assert "action_plan" in log.recommendation_data


def test_invalidate_cache_uses_soft_delete_not_hard_delete():
    svc = RecommendationService()
    db = MagicMock()
    student_id = uuid4()
    row = SimpleNamespace(student_id=student_id, deleted_at=None)
    q = MagicMock()
    q.filter.return_value = q
    q.all.return_value = [row]
    db.query.return_value = q

    with patch("app.services.ai.recommendation_service.redis_manager") as rm:
        rm.redis_client = None
        asyncio.run(svc.invalidate_student_recommendation_cache(db, student_id))
        assert row.deleted_at is not None
        assert isinstance(row.deleted_at, datetime)
        q.delete.assert_not_called()
        db.commit.assert_called_once()
