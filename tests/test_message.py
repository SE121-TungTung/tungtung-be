"""Unit tests for the current split message-service modules."""
from unittest.mock import MagicMock
from uuid import uuid4


from app.models.message import MessageType
from app.services.message.sender_service import MessageSenderService


def test_get_or_create_direct_room_creates_sorted_participants():
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    repo = MagicMock()
    room = MagicMock(id=uuid4())
    repo.create.return_value = room
    service = MessageSenderService()
    service.chat_room_repo = repo
    sender_id, receiver_id = uuid4(), uuid4()

    result = service._get_or_create_direct_room(db, sender_id, receiver_id)

    assert result is room
    created = repo.create.call_args.kwargs["obj_in"]
    assert created["room_type"] == MessageType.DIRECT.value
    assert [created["participant1_id"], created["participant2_id"]] == sorted(
        [sender_id, receiver_id], key=str
    )
    db.flush.assert_called_once()


