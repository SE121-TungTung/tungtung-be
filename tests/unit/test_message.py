from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.core.exceptions import APIException
from app.models.message import Message, MessageStatus, MessageType
from app.schemas.base_schema import PaginationResponse
from app.schemas.message.message import MessageCreate, MessageResponse
from app.services.message.conversation_service import ConversationService
from app.services.message.sender_service import MessageSenderService


@pytest.fixture
def mock_repos():
    return {
        "message_repo": MagicMock(),
        "recipient_repo": MagicMock(),
        "chat_room_repo": MagicMock(),
    }


@pytest.fixture
def sender_service_instance(mock_repos):
    service = MessageSenderService()
    service.message_repo = mock_repos["message_repo"]
    service.recipient_repo = mock_repos["recipient_repo"]
    service.chat_room_repo = mock_repos["chat_room_repo"]
    return service


@pytest.fixture
def sender_receiver_ids():
    return uuid4(), uuid4()


@pytest.mark.parametrize("order_swap", [False, True])
def test_get_or_create_direct_room_create(
    sender_service_instance, mock_repos, sender_receiver_ids, order_swap
):
    sender_id, receiver_id = sender_receiver_ids

    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = None
    mock_db.flush = MagicMock()

    mock_room = MagicMock()
    mock_room.id = uuid4()
    mock_repos["chat_room_repo"].create.return_value = mock_room

    if order_swap:
        room = sender_service_instance._get_or_create_direct_room(
            mock_db, receiver_id, sender_id
        )
    else:
        room = sender_service_instance._get_or_create_direct_room(
            mock_db, sender_id, receiver_id
        )

    mock_repos["chat_room_repo"].create.assert_called_once()
    assert room == mock_room

    _, kwargs = mock_repos["chat_room_repo"].create.call_args
    created_data = kwargs["obj_in"]
    sorted_ids = sorted([str(sender_id), str(receiver_id)])
    assert str(created_data["participant1_id"]) == sorted_ids[0]
    assert str(created_data["participant2_id"]) == sorted_ids[1]


def test_get_or_create_direct_room_get_existing(
    sender_service_instance, mock_repos, sender_receiver_ids
):
    sender_id, receiver_id = sender_receiver_ids

    mock_db = MagicMock()
    mock_room = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = mock_room

    room = sender_service_instance._get_or_create_direct_room(
        mock_db, sender_id, receiver_id
    )

    mock_repos["chat_room_repo"].create.assert_not_called()
    assert room == mock_room


@pytest.mark.asyncio
async def test_handle_new_message_direct_success(
    sender_service_instance, mock_repos, sender_receiver_ids
):
    sender_id, receiver_id = sender_receiver_ids
    room_id = uuid4()
    now = datetime.now(timezone.utc)

    mock_room = SimpleNamespace(
        id=room_id,
        room_type=MessageType.DIRECT,
        participant1_id=sender_id,
        participant2_id=receiver_id,
        title="Direct Chat",
        last_message_at=None,
    )

    created_msg = SimpleNamespace(
        id=uuid4(),
        sender_id=sender_id,
        chat_room_id=room_id,
        sender=None,
        chat_room=mock_room,
        message_type=MessageType.DIRECT.value,
        content="Hello B",
        attachments=[],
        priority="normal",
        status=MessageStatus.SENT.value,
        created_at=now,
        updated_at=now,
    )
    mock_repos["message_repo"].create.return_value = created_msg

    mock_db = MagicMock()
    mock_db.query.return_value.options.return_value.filter.return_value.first.return_value = (
        created_msg
    )

    mock_ws = MagicMock()
    mock_ws.send_to_user = AsyncMock(return_value={"sent": 1, "queued": False})

    payload = MessageCreate(receiver_id=receiver_id, content="Hello B")

    with patch("app.services.infra.websocket.websocket_manager", mock_ws), patch.object(
        sender_service_instance, "_get_or_create_direct_room", return_value=mock_room
    ):
        result = await sender_service_instance.handle_new_message(
            mock_db, sender_id, payload
        )

    assert isinstance(result, MessageResponse)
    assert result.id == created_msg.id
    assert result.content == "Hello B"
    mock_repos["message_repo"].create.assert_called_once()
    assert mock_repos["recipient_repo"].create.call_count == 2
    assert mock_ws.send_to_user.call_count == 2


@pytest.mark.asyncio
async def test_handle_new_message_missing_content_raises(
    sender_service_instance, mock_repos, sender_receiver_ids
):
    sender_id, receiver_id = sender_receiver_ids
    payload = MessageCreate(receiver_id=receiver_id, content="   ")

    with pytest.raises(APIException) as exc_info:
        await sender_service_instance.handle_new_message(MagicMock(), sender_id, payload)

    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "MISSING_CONTENT"
    mock_repos["message_repo"].create.assert_not_called()


@pytest.mark.asyncio
async def test_handle_new_message_missing_target_raises(
    sender_service_instance, mock_repos, sender_receiver_ids
):
    sender_id, _ = sender_receiver_ids
    payload = MessageCreate(content="Hello without target")

    with pytest.raises(APIException) as exc_info:
        await sender_service_instance.handle_new_message(MagicMock(), sender_id, payload)

    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "INVALID_TARGET"
    mock_repos["message_repo"].create.assert_not_called()


@pytest.mark.asyncio
async def test_get_chat_history_filters_deleted_and_maps_flags(sender_receiver_ids):
    user_id, other_id = sender_receiver_ids
    room_id = uuid4()
    now = datetime.now(timezone.utc)

    room = SimpleNamespace(
        id=room_id,
        room_type=MessageType.DIRECT,
        participant1_id=user_id,
        participant2_id=other_id,
        deleted_at=None,
        is_active=True,
    )
    member = SimpleNamespace(
        chat_room_id=room_id,
        user_id=user_id,
        last_cleared_at=None,
    )

    msg_1 = MagicMock(spec=Message)
    msg_1.id = uuid4()
    msg_1.sender_id = user_id
    msg_1.chat_room_id = room_id
    msg_1.sender = None
    msg_1.message_type = MessageType.DIRECT
    msg_1.content = "Active"
    msg_1.attachments = []
    msg_1.priority = "normal"
    msg_1.status = MessageStatus.SENT
    msg_1.created_at = now
    msg_1.updated_at = now

    msg_2 = MagicMock(spec=Message)
    msg_2.id = uuid4()
    msg_2.sender_id = other_id
    msg_2.chat_room_id = room_id
    msg_2.sender = None
    msg_2.message_type = MessageType.DIRECT
    msg_2.content = "Deleted"
    msg_2.attachments = []
    msg_2.priority = "normal"
    msg_2.status = MessageStatus.SENT
    msg_2.created_at = now
    msg_2.updated_at = now

    # ConversationService queries: ChatRoom -> first(), ChatRoomMember -> first(), Message -> options().filter()...
    room_query = MagicMock()
    room_query.filter.return_value.first.return_value = room

    member_query = MagicMock()
    member_query.filter.return_value.first.return_value = member

    msg_chain = MagicMock()
    msg_chain.filter.return_value = msg_chain
    msg_chain.count.return_value = 2
    msg_chain.order_by.return_value.offset.return_value.limit.return_value.all.return_value = [
        msg_1,
        msg_2,
    ]
    msg_query = MagicMock()
    msg_query.options.return_value = msg_chain

    mock_db = MagicMock()
    mock_db.query.side_effect = [room_query, member_query, msg_query]

    statuses = {
        msg_1.id: {
            "read_at": now,
            "starred": True,
            "deleted": False,
            "archived": False,
        },
        msg_2.id: {
            "read_at": None,
            "starred": False,
            "deleted": True,
            "archived": False,
        },
    }

    service = ConversationService()
    with (
        patch(
            "app.services.message.conversation_service.recipient_repo.get_statuses_for_user",
            return_value=statuses,
        ),
        patch(
            "app.services.message.conversation_service.get_center_support_user",
            return_value=SimpleNamespace(id=uuid4()),
        ),
    ):
        resp = await service.get_chat_history(mock_db, room_id, user_id)

    assert isinstance(resp, PaginationResponse)
    assert resp.meta.total == 2
    assert len(resp.data) == 1
    assert resp.data[0].id == msg_1.id
    assert resp.data[0].is_read is True
    assert resp.data[0].is_starred is True
