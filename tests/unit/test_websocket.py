import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, call, patch
from uuid import uuid4

import pytest
from fastapi import WebSocket

from app.services.infra.websocket import ConnectionManager, websocket_manager


@pytest.fixture
def manager_instance():
    new_manager = ConnectionManager()
    new_manager.start_heartbeat = MagicMock()
    return new_manager


@pytest.fixture
def mock_websocket():
    mock_ws = MagicMock(spec=WebSocket)
    mock_ws.accept = AsyncMock()
    mock_ws.send_json = AsyncMock()
    mock_ws.receive_json = AsyncMock()
    return mock_ws


@pytest.fixture
def user_ids():
    return uuid4(), uuid4()


def test_global_websocket_manager_instance():
    assert isinstance(websocket_manager, ConnectionManager)


@pytest.mark.asyncio
async def test_connect_and_disconnect_single_device(manager_instance, mock_websocket, user_ids):
    user_id, _ = user_ids

    conn_id = await manager_instance.connect(mock_websocket, user_id)

    assert user_id in manager_instance.active_connections
    assert conn_id in manager_instance.connection_metadata
    manager_instance.start_heartbeat.assert_called_once()
    assert await manager_instance.is_user_online(user_id) is True

    await manager_instance.disconnect(conn_id, user_id)

    assert user_id not in manager_instance.active_connections
    assert conn_id not in manager_instance.connection_metadata
    assert await manager_instance.is_user_online(user_id) is False


@pytest.mark.asyncio
async def test_connect_multiple_devices(manager_instance, mock_websocket, user_ids):
    user_id, _ = user_ids

    conn_id_1 = await manager_instance.connect(mock_websocket, user_id)

    mock_ws_2 = MagicMock(spec=WebSocket)
    mock_ws_2.accept = AsyncMock()
    mock_ws_2.send_json = AsyncMock()
    conn_id_2 = await manager_instance.connect(mock_ws_2, user_id)

    assert len(manager_instance.active_connections[user_id]) == 2

    await manager_instance.disconnect(conn_id_1, user_id)
    assert len(manager_instance.active_connections[user_id]) == 1

    await manager_instance.disconnect(conn_id_2, user_id)
    assert user_id not in manager_instance.active_connections


@pytest.mark.asyncio
async def test_send_personal_message_online(manager_instance, mock_websocket, user_ids):
    user_id, _ = user_ids
    await manager_instance.connect(mock_websocket, user_id)
    mock_websocket.send_json.reset_mock()

    message = {"data": "test_online"}
    result = await manager_instance.send_personal_message(message, user_id)

    mock_websocket.send_json.assert_called_once_with(message)
    assert result["sent"] == 1
    assert result["queued"] is False
    assert await manager_instance.is_user_online(user_id) is True


@pytest.mark.asyncio
async def test_send_personal_message_offline_queuing(manager_instance, user_ids):
    user_id, _ = user_ids
    message = {"data": "test_offline"}

    result = await manager_instance.send_personal_message(message, user_id)

    assert result["sent"] == 0
    assert result["queued"] is True
    assert len(manager_instance.message_queues[user_id]) == 1
    assert manager_instance.message_queues[user_id][0] == message


@pytest.mark.asyncio
async def test_send_queued_messages_on_reconnect(manager_instance):
    user_id = uuid4()
    ws = MagicMock()
    ws.send_json = AsyncMock()

    msg1 = {"id": 1, "text": "hello"}
    msg2 = {"id": 2, "text": "world"}
    manager_instance.message_queues[user_id].append(msg1)
    manager_instance.message_queues[user_id].append(msg2)

    await manager_instance.connect(ws, user_id)

    assert ws.send_json.call_count == 2
    ws.send_json.assert_has_calls([call(msg1), call(msg2)], any_order=False)
    assert len(manager_instance.message_queues[user_id]) == 0


@pytest.mark.asyncio
async def test_check_stale_connections(manager_instance, user_ids):
    user_id_stale, user_id_active = user_ids
    conn_id_stale = "stale_1"
    conn_id_active = "active_1"

    now = datetime(2025, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
    manager_instance.connection_metadata[conn_id_stale] = {
        "user_id": user_id_stale,
        "connected_at": now - timedelta(seconds=120),
        "last_ping": now - timedelta(seconds=100),
    }
    manager_instance.connection_metadata[conn_id_active] = {
        "user_id": user_id_active,
        "connected_at": now - timedelta(seconds=30),
        "last_ping": now - timedelta(seconds=10),
    }

    with patch("app.services.infra.websocket.datetime") as mock_datetime, patch.object(
        manager_instance, "disconnect", new=AsyncMock()
    ) as mock_disconnect:
        mock_datetime.now.return_value = now
        await manager_instance._check_stale_connections()
        mock_disconnect.assert_called_once_with(conn_id_stale, user_id_stale)

    assert conn_id_active in manager_instance.connection_metadata


@pytest.mark.asyncio
async def test_handle_ping_updates_timestamp(manager_instance, mock_websocket, user_ids):
    user_id, _ = user_ids

    conn_id = await manager_instance.connect(mock_websocket, user_id)
    initial_timestamp = manager_instance.connection_metadata[conn_id]["last_ping"]

    await asyncio.sleep(0.01)
    await manager_instance.handle_ping(conn_id)

    new_timestamp = manager_instance.connection_metadata[conn_id]["last_ping"]
    assert new_timestamp > initial_timestamp
