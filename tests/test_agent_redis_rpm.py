from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from starlette.requests import Request

from app.core.rate_limit import (
    RateLimiter,
    _memory_store,
    agent_user_rpm_limiter,
    public_agent_ip_rpm_limiter,
)
from app.models.user import UserRole
from app.routers.chatbot import UserChatRequest, chat_with_ai, _check_agent_redis_rpm
from app.routers.public import PublicChatRequest, public_chat_with_ai


def _make_request(ip: str = "10.0.0.55") -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/chatbot/ask",
        "headers": [(b"x-forwarded-for", ip.encode())],
        "client": (ip, 12345),
    }
    return Request(scope)


@pytest.mark.asyncio
async def test_rate_limiter_try_consume_degrades_gracefully():
    _memory_store.clear()
    limiter = RateLimiter(
        resource="test_rpm_graceful",
        role_limits={UserRole.STUDENT: 2},
        default_limit=2,
        period_seconds=60,
        by_ip=False,
    )
    uid = uuid4()

    with patch("app.core.rate_limit.redis_manager") as mock_redis:
        mock_redis.redis_client = None
        ok1, info1 = await limiter.try_consume(uid, UserRole.STUDENT)
        ok2, info2 = await limiter.try_consume(uid, UserRole.STUDENT)
        ok3, info3 = await limiter.try_consume(uid, UserRole.STUDENT)

    assert ok1 is True and info1["remaining"] == 1
    assert ok2 is True and info2["remaining"] == 0
    assert ok3 is False and info3["limit"] == 2


@pytest.mark.asyncio
async def test_chatbot_gateway_passes_agent_rpm_exceeded_flag():
    _memory_store.clear()
    fake_user = MagicMock()
    fake_user.id = uuid4()
    fake_user.role = UserRole.STUDENT

    req = _make_request("192.168.10.22")
    payload = UserChatRequest(message="Lịch học tuần này của mình?")
    mock_db = MagicMock()

    with (
        patch("app.core.rate_limit.redis_manager") as mock_redis,
        patch("app.routers.chatbot.chatbot_user_limiter.check_and_consume", new=AsyncMock(return_value={"remaining": 49})),
        patch("app.routers.chatbot._safe_build_catalog_snapshot", new=AsyncMock(return_value={"total_active_courses": 1})),
        patch("app.routers.chatbot.chatbot_service.ask_bot", new=AsyncMock(return_value={"reply": "OK", "mode": "rag_fallback"})) as mock_ask,
    ):
        mock_redis.redis_client = None
        # Tiêu thụ hết 10 lượt RPM của student
        for _ in range(10):
            ok, _, _ = await _check_agent_redis_rpm(req, fake_user)
            assert ok is True

        # Lượt thứ 11 vượt ngưỡng RPM -> vẫn trả về 200 nhưng gửi agent_rpm_exceeded=True sang chatbot
        resp = await chat_with_ai(request=payload, http_request=req, db=mock_db, current_user=fake_user)
        assert resp.data["mode"] == "rag_fallback"
        mock_ask.assert_awaited_once()
        kwargs = mock_ask.await_args.kwargs
        assert kwargs["agent_rpm_exceeded"] is True
        assert kwargs["gateway_rpm_checked"] is True


@pytest.mark.asyncio
async def test_public_gateway_enforces_ip_agent_rpm_flag():
    _memory_store.clear()
    req = _make_request("203.0.113.77")
    payload = PublicChatRequest(message="Hiện có bao nhiêu khóa học?")
    mock_db = MagicMock()

    with (
        patch("app.core.rate_limit.redis_manager") as mock_redis,
        patch("app.routers.public.public_chatbot_ip_limiter.check_and_consume", new=AsyncMock(return_value={"remaining": 4})),
        patch("app.routers.public._safe_build_catalog_snapshot", new=AsyncMock(return_value={"total_active_courses": 2})),
        patch("app.routers.public.chatbot_service.ask_bot", new=AsyncMock(return_value={"reply": "OK", "mode": "rag_fallback"})) as mock_ask,
    ):
        mock_redis.redis_client = None
        # Đã vượt ngưỡng public IP RPM (5 lượt/phút)
        for _ in range(5):
            ok, _ = await public_agent_ip_rpm_limiter.try_consume(identifier="203.0.113.77", role=None)
            assert ok is True

        resp = await public_chat_with_ai(request=req, payload=payload, db=mock_db, current_user=None)
        assert resp.data["mode"] == "rag_fallback"
        kwargs = mock_ask.await_args.kwargs
        assert kwargs["agent_rpm_exceeded"] is True
        assert kwargs["gateway_rpm_checked"] is True


@pytest.mark.asyncio
async def test_chatbot_service_reuses_singleton_httpx_client():
    from app.services.ai.chatbot_service import ChatbotService

    svc = ChatbotService()
    c1 = svc._get_http_client()
    c2 = svc._get_http_client()
    assert c1 is c2
    assert c1.is_closed is False
    await svc.close()
    assert svc._http_client is None
    assert c1.is_closed is True


@pytest.mark.asyncio
async def test_public_catalog_snapshot_redis_cache_hit():
    from app.services.ai.agent_tools_service import AgentToolsService, PUBLIC_CATALOG_CACHE_KEY

    svc = AgentToolsService()
    store: dict[str, str] = {}
    fake_redis = MagicMock()
    fake_redis.get = AsyncMock(side_effect=lambda k: store.get(k))
    fake_redis.set = AsyncMock(side_effect=lambda k, v, ex=None: store.__setitem__(k, v))
    fake_redis.delete = AsyncMock(side_effect=lambda k: store.pop(k, None))

    mock_db = MagicMock()
    courses_payload = {"courses": [{"id": "c1", "name": "IELTS F"}], "total_active_courses": 1}
    classes_payload = {"classes": [], "total_open_classes": 0}

    with (
        patch("app.services.ai.agent_tools_service.redis_manager") as mock_rm,
        patch.object(svc, "get_active_courses_catalog", new=AsyncMock(return_value=courses_payload)) as mock_c,
        patch.object(svc, "get_open_classes_catalog", new=AsyncMock(return_value=classes_payload)) as mock_cl,
    ):
        mock_rm.redis_client = fake_redis
        snap1 = await svc.build_public_catalog_snapshot(mock_db)
        snap2 = await svc.build_public_catalog_snapshot(mock_db)

    assert snap1 == snap2
    assert PUBLIC_CATALOG_CACHE_KEY in store
    assert mock_c.await_count == 1
    assert mock_cl.await_count == 1
