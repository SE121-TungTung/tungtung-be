from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core import config as app_config
from app.core.database import get_db
from app.core.rate_limit import _memory_store, chatbot_user_limiter
from app.dependencies import get_current_user_optional
from app.main import app
from app.models.finance import InvoiceStatus
from app.models.test import AttemptStatus
from app.models.user import UserRole
from app.services.ai.agent_tools_service import AgentToolsService

client = TestClient(app, base_url="http://testserver/api/v1")


@pytest.fixture(autouse=True)
def cleanup_state():
    _memory_store.clear()
    yield
    app.dependency_overrides.clear()
    _memory_store.clear()


def _make_user(role: UserRole = UserRole.STUDENT, deleted_at=None):
    return SimpleNamespace(
        id=uuid4(),
        email=f"{role.value}@example.com",
        first_name="Test",
        last_name=role.value.title(),
        role=role,
        deleted_at=deleted_at,
    )


def _chainable_query(*, all_return=None, first_return=None, count_return=0):
    q = MagicMock()
    q.filter.return_value = q
    q.join.return_value = q
    q.options.return_value = q
    q.order_by.return_value = q
    q.limit.return_value = q
    q.count.return_value = count_return
    q.first.return_value = first_return
    q.all.return_value = all_return if all_return is not None else []
    return q


def _filter_sql_text(query_mock) -> str:
    return " ".join(
        str(arg) for call in query_mock.filter.call_args_list for arg in call.args
    )


@pytest.mark.asyncio
async def test_service_get_user_quota_status_does_not_consume_quota():
    user = _make_user(UserRole.GUEST_STUDENT)
    db = MagicMock()
    svc = AgentToolsService()
    fake_redis = SimpleNamespace(redis_client=None)

    with (
        patch("app.core.rate_limit.redis_manager", fake_redis),
        patch("app.services.system.quota_service.flashcard_deck_repo.count_by_user", return_value=1),
        patch("app.services.system.quota_service._adaptive_session_repo.count_today_sessions", return_value=1),
    ):
        await chatbot_user_limiter.check_and_consume(user.id, role=UserRole.GUEST_STUDENT)

        q1 = await svc.get_user_quota_status(db, user)
        q2 = await svc.get_user_quota_status(db, user)

        assert q1["role"] == "guest_student"
        assert q1["is_freemium"] is True
        assert q1["chatbot"]["used"] == 1
        assert q1["chatbot"]["limit"] == 10
        assert q1["chatbot"]["remaining"] == 9
        assert q2["chatbot"]["used"] == 1
        assert q2["chatbot"]["remaining"] == 9
        assert q1["flashcard_decks"]["used"] == 1
        assert q1["adaptive_quiz"]["used"] == 1


def test_service_get_user_test_attempts_summary_soft_delete_and_clamp():
    user = _make_user(UserRole.GUEST_STUDENT)
    now = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    attempt = SimpleNamespace(
        id=uuid4(),
        test=SimpleNamespace(title="IELTS Academic Mock 01"),
        status=AttemptStatus.GRADED,
        band_score=Decimal("6.5"),
        total_score=Decimal("28.0"),
        percentage_score=Decimal("70.0"),
        started_at=now,
        submitted_at=now + timedelta(minutes=55),
    )
    q = _chainable_query(all_return=[attempt], count_return=1)
    db = MagicMock()
    db.query.return_value = q

    svc = AgentToolsService()
    res = svc.get_user_test_attempts_summary(db, user, limit=99)

    assert res["total_attempts"] == 1
    assert len(res["attempts"]) == 1
    item = res["attempts"][0]
    assert item["test_title"] == "IELTS Academic Mock 01"
    assert item["status"] == "graded"
    assert item["band_score"] == 6.5
    assert item["total_score"] == 28.0
    assert item["percentage_score"] == 70.0
    q.limit.assert_called_with(10)

    sql_text = _filter_sql_text(q)
    assert "test_attempts.deleted_at IS NULL" in sql_text
    assert "tests.deleted_at IS NULL" in sql_text


def test_service_get_user_flashcard_progress_naive_and_aware_dates():
    user = _make_user(UserRole.GUEST_STUDENT)
    now_utc = datetime.now(timezone.utc)
    past_naive = (now_utc - timedelta(hours=2)).replace(tzinfo=None)
    past_aware = now_utc - timedelta(days=1)
    future_aware = now_utc + timedelta(days=3)

    decks = [
        SimpleNamespace(id=uuid4(), card_count=15),
        SimpleNamespace(id=uuid4(), card_count=20),
    ]
    reviews = [
        SimpleNamespace(repetition_count=3, due_date=past_naive, is_starred=True),
        SimpleNamespace(repetition_count=1, due_date=past_aware, is_starred=False),
        SimpleNamespace(repetition_count=0, due_date=future_aware, is_starred=True),
        SimpleNamespace(repetition_count=2, due_date=None, is_starred=False),
    ]

    deck_q = _chainable_query(all_return=decks)
    review_q = _chainable_query(all_return=reviews)
    db = MagicMock()
    db.query.side_effect = [deck_q, review_q]

    svc = AgentToolsService()
    res = svc.get_user_flashcard_progress(db, user)

    assert res == {
        "deck_count": 2,
        "total_cards_in_my_decks": 35,
        "reviewed_cards": 3,
        "due_cards": 2,
        "starred_cards": 2,
    }
    assert "flashcard_decks.deleted_at IS NULL" in _filter_sql_text(deck_q)
    assert "flashcard_reviews.deleted_at IS NULL" in _filter_sql_text(review_q)


def test_service_get_student_invoices_summary_totals_and_soft_delete():
    student = _make_user(UserRole.STUDENT)
    now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    inv_pending_1 = SimpleNamespace(
        id=uuid4(),
        original_amount=Decimal("8500000"),
        discount_amount=Decimal("500000"),
        final_amount=Decimal("8000000"),
        status=InvoiceStatus.PENDING,
        due_date=now + timedelta(days=7),
        created_at=now,
    )
    inv_pending_2 = SimpleNamespace(
        id=uuid4(),
        original_amount=Decimal("2000000"),
        discount_amount=Decimal("0"),
        final_amount=Decimal("2000000"),
        status=InvoiceStatus.PENDING,
        due_date=now + timedelta(days=10),
        created_at=now - timedelta(days=1),
    )
    inv_paid = SimpleNamespace(
        id=uuid4(),
        original_amount=Decimal("4500000"),
        discount_amount=Decimal("0"),
        final_amount=Decimal("4500000"),
        status=InvoiceStatus.PAID,
        due_date=now - timedelta(days=10),
        created_at=now - timedelta(days=20),
    )

    q = _chainable_query(all_return=[inv_pending_1, inv_pending_2, inv_paid])
    db = MagicMock()
    db.query.return_value = q

    svc = AgentToolsService()
    res = svc.get_student_invoices_summary(db, student, limit=2)

    assert res["pending_count"] == 2
    assert res["pending_total_vnd"] == 10000000.0
    assert res["paid_count"] == 1
    assert res["total_invoices"] == 3
    assert len(res["invoices"]) == 2
    assert res["invoices"][0]["status"] == "pending"
    assert res["invoices"][0]["final_amount"] == 8000000.0
    assert "invoices.deleted_at IS NULL" in _filter_sql_text(q)


def test_service_get_student_roadmap_today_empty_and_populated():
    student = _make_user(UserRole.STUDENT)
    svc = AgentToolsService()

    q_empty = _chainable_query(first_return=None)
    db_empty = MagicMock()
    db_empty.query.return_value = q_empty
    res_empty = svc.get_student_roadmap_today(db_empty, student)
    assert res_empty == {
        "has_roadmap": False,
        "predicted_band": None,
        "target_band": None,
        "weakest_skill": None,
        "estimated_weeks": None,
        "recommendation_type": None,
        "recommendation_data": None,
        "learning_path": None,
        "generated_at": None,
    }
    assert "recommendation_logs.deleted_at IS NULL" in _filter_sql_text(q_empty)

    now = datetime(2026, 12, 14, 7, 30, tzinfo=timezone.utc)
    rec = SimpleNamespace(
        predicted_band=Decimal("5.5"),
        target_band=Decimal("7.0"),
        weakest_skill="writing",
        estimated_weeks=12,
        recommendation_type="daily_practice",
        recommendation_data={"title": "Luyện Task 2 Body Paragraph"},
        learning_path={"milestones": [{"week": 1, "focus": "Coherence"}]},
        generated_at=now,
    )
    q_hit = _chainable_query(first_return=rec)
    db_hit = MagicMock()
    db_hit.query.return_value = q_hit
    res_hit = svc.get_student_roadmap_today(db_hit, student)

    assert res_hit["has_roadmap"] is True
    assert res_hit["predicted_band"] == 5.5
    assert res_hit["target_band"] == 7.0
    assert res_hit["weakest_skill"] == "writing"
    assert res_hit["estimated_weeks"] == 12
    assert res_hit["recommendation_type"] == "daily_practice"
    assert res_hit["recommendation_data"] == {"title": "Luyện Task 2 Body Paragraph"}
    assert res_hit["learning_path"] == {"milestones": [{"week": 1, "focus": "Coherence"}]}
    assert res_hit["generated_at"] == now.isoformat()


def test_phase_b_endpoints_rbac_and_happy_paths():
    guest_student = _make_user(UserRole.GUEST_STUDENT)
    student = _make_user(UserRole.STUDENT)
    teacher = _make_user(UserRole.TEACHER)

    app.dependency_overrides[get_db] = lambda: MagicMock()

    # 1. Unauthenticated guest -> 401 on all 5 /me/* endpoints
    app.dependency_overrides[get_current_user_optional] = lambda: None
    for path in (
        "/chatbot/agent-tools/me/quota-status",
        "/chatbot/agent-tools/me/test-attempts",
        "/chatbot/agent-tools/me/flashcard-progress",
        "/chatbot/agent-tools/me/invoices-summary",
        "/chatbot/agent-tools/me/roadmap-today",
    ):
        resp = client.get(path)
        assert resp.status_code == 401, f"Expected 401 for unauthenticated {path}, got {resp.status_code}"

    # 2. guest_student -> 403 on student-only endpoints (/me/invoices-summary, /me/roadmap-today, /my-classes)
    app.dependency_overrides[get_current_user_optional] = lambda: guest_student
    for forbidden_path in (
        "/chatbot/agent-tools/me/invoices-summary",
        "/chatbot/agent-tools/me/roadmap-today",
        "/chatbot/agent-tools/my-classes",
    ):
        resp = client.get(forbidden_path)
        assert resp.status_code == 403, f"Expected 403 for guest_student on {forbidden_path}, got {resp.status_code}"
        assert resp.json()["error"]["code"] == "AGENT_TOOL_FORBIDDEN_ROLE"

    # 3. teacher -> 403 on all 5 /me/* endpoints
    app.dependency_overrides[get_current_user_optional] = lambda: teacher
    for path in (
        "/chatbot/agent-tools/me/quota-status",
        "/chatbot/agent-tools/me/test-attempts",
        "/chatbot/agent-tools/me/flashcard-progress",
        "/chatbot/agent-tools/me/invoices-summary",
        "/chatbot/agent-tools/me/roadmap-today",
    ):
        resp = client.get(path)
        assert resp.status_code == 403, f"Expected 403 for teacher on {path}, got {resp.status_code}"

    # 4. guest_student happy paths on allowed /me/* endpoints
    app.dependency_overrides[get_current_user_optional] = lambda: guest_student
    with (
        patch(
            "app.routers.chatbot.agent_tools_service.get_user_quota_status",
            new=AsyncMock(return_value={"role": "guest_student", "is_freemium": True, "chatbot": {"used": 2, "limit": 10, "remaining": 8}}),
        ) as m_quota,
        patch(
            "app.routers.chatbot.agent_tools_service.get_user_test_attempts_summary",
            return_value={"total_attempts": 1, "attempts": [{"attempt_id": "a1", "band_score": 6.0}]},
        ) as m_attempts,
        patch(
            "app.routers.chatbot.agent_tools_service.get_user_flashcard_progress",
            return_value={"deck_count": 1, "total_cards_in_my_decks": 10, "reviewed_cards": 5, "due_cards": 2, "starred_cards": 1},
        ) as m_flash,
    ):
        r1 = client.get("/chatbot/agent-tools/me/quota-status")
        assert r1.status_code == 200
        assert r1.json()["data"]["role"] == "guest_student"
        m_quota.assert_awaited_once()

        r2 = client.get("/chatbot/agent-tools/me/test-attempts?limit=3")
        assert r2.status_code == 200
        assert r2.json()["data"]["total_attempts"] == 1
        m_attempts.assert_called_once()
        assert m_attempts.call_args.kwargs["limit"] == 3

        r3 = client.get("/chatbot/agent-tools/me/flashcard-progress")
        assert r3.status_code == 200
        assert r3.json()["data"]["due_cards"] == 2
        m_flash.assert_called_once()

    # 5. official student happy paths on all 5 /me/* endpoints (also via internal x-api-key + x-agent-user-id)
    app.dependency_overrides[get_current_user_optional] = lambda: None
    db_internal = MagicMock()
    db_internal.query.return_value = _chainable_query(first_return=student)
    app.dependency_overrides[get_db] = lambda: db_internal

    with (
        patch.object(app_config.settings, "CHATBOT_API_KEY", "test-internal-secret"),
        patch(
            "app.routers.chatbot.agent_tools_service.get_user_quota_status",
            new=AsyncMock(return_value={"role": "student", "is_freemium": False}),
        ),
        patch(
            "app.routers.chatbot.agent_tools_service.get_user_test_attempts_summary",
            return_value={"total_attempts": 2, "attempts": []},
        ),
        patch(
            "app.routers.chatbot.agent_tools_service.get_user_flashcard_progress",
            return_value={"deck_count": 3, "total_cards_in_my_decks": 50, "reviewed_cards": 40, "due_cards": 4, "starred_cards": 5},
        ),
        patch(
            "app.routers.chatbot.agent_tools_service.get_student_invoices_summary",
            return_value={"pending_count": 1, "pending_total_vnd": 8500000.0, "paid_count": 0, "total_invoices": 1, "invoices": []},
        ) as m_inv,
        patch(
            "app.routers.chatbot.agent_tools_service.get_student_roadmap_today",
            return_value={"has_roadmap": True, "predicted_band": 6.0, "target_band": 7.5},
        ) as m_road,
    ):
        headers = {"x-api-key": "test-internal-secret", "x-agent-user-id": str(student.id)}
        assert client.get("/chatbot/agent-tools/me/quota-status", headers=headers).status_code == 200
        assert client.get("/chatbot/agent-tools/me/test-attempts", headers=headers).status_code == 200
        assert client.get("/chatbot/agent-tools/me/flashcard-progress", headers=headers).status_code == 200

        r_inv = client.get("/chatbot/agent-tools/me/invoices-summary?limit=5", headers=headers)
        assert r_inv.status_code == 200
        assert r_inv.json()["data"]["pending_total_vnd"] == 8500000.0
        assert m_inv.call_args.kwargs["limit"] == 5

        r_road = client.get("/chatbot/agent-tools/me/roadmap-today", headers=headers)
        assert r_road.status_code == 200
        assert r_road.json()["data"]["has_roadmap"] is True
        assert r_road.json()["data"]["target_band"] == 7.5
        m_road.assert_called_once()
