from uuid import UUID
from typing import Optional, Any
from sqlalchemy.orm import Session, joinedload
from datetime import datetime, timezone
from fastapi import HTTPException

# Import Models & Schemas
from app.core.exceptions import APIException
from app.models.message import Message, ChatRoom, ChatRoomMember, MessageType, MessageStatus
from app.models.user import User, UserRole
from app.models.notification import NotificationType, NotificationPriority
from app.schemas.message.message import MessageCreate, MessageResponse
from app.schemas.system.notification import NotificationCreate
from app.services.message.center_support_service import (
    CENTER_ADMIN_ROLES,
    assert_guest_messaging_allowed,
    get_center_support_user,
    is_center_admin_role,
    is_center_room,
)

from app.repositories.message import (
    message_repository, 
    recipient_repository, 
    chat_room_repository
)

class MessageSenderService:
    def __init__(self):
        self.message_repo = message_repository
        self.recipient_repo = recipient_repository
        self.chat_room_repo = chat_room_repository

    @staticmethod
    def _msg_field(message_data: Any, key: str, default: Any = None) -> Any:
        if isinstance(message_data, dict):
            return message_data.get(key, default)
        return getattr(message_data, key, default)

    async def handle_new_message(
        self, 
        db: Session, 
        sender_id: UUID, 
        message_data: Any,
        background_tasks: Optional[Any] = None,
        current_user: Optional[User] = None,
    ) -> MessageResponse: # Ép kiểu trả về tường minh
        """
        Handle new message with WebSocket support for both Direct and Group chats
        """
        # (Import bên trong hàm để tránh Circular Import - Tốt)
        from app.services.infra.websocket import websocket_manager as manager
        from app.services.system.notification_service import notification_service
        # Giả định có import NotificationCreate, NotificationType, NotificationPriority

        # ============================================================
        # 1. VALIDATION
        # ============================================================
        room_id = self._msg_field(message_data, 'room_id')
        conversation_id = self._msg_field(message_data, 'conversation_id')
        real_room_id = room_id or conversation_id

        receiver_id = self._msg_field(message_data, 'receiver_id')
        content = self._msg_field(message_data, 'content')
        as_center = bool(self._msg_field(message_data, 'as_center', False))
        
        if not content or not str(content).strip():
            raise APIException(status_code=400, code="MISSING_CONTENT", message="Message content is required")

        sender_user = current_user or (
            db.query(User).filter(User.id == sender_id, User.deleted_at.is_(None)).first()
        )
        is_admin = is_center_admin_role(sender_user.role if sender_user else None)
        is_guest = bool(sender_user and sender_user.role in (UserRole.GUEST, UserRole.GUEST_STUDENT))

        _cached_center_user: Optional[User] = None

        def _get_center_user() -> User:
            nonlocal _cached_center_user
            if _cached_center_user is None:
                _cached_center_user = get_center_support_user(db)
            return _cached_center_user

        effective_sender_id = sender_id
        acted_by_user_id: Optional[UUID] = None
        
        # ============================================================
        # 2. XÁC ĐỊNH PHÒNG CHAT & PHÂN QUYỀN
        # ============================================================
        if real_room_id:
            room = db.query(ChatRoom).filter(
                ChatRoom.id == real_room_id,
                ChatRoom.deleted_at.is_(None),
                ChatRoom.is_active.is_(True)
            ).first()

            if not room:
                raise APIException(status_code=404, code="ROOM_NOT_FOUND", message="Chat room not found")
            
            # Verify quyền
            if room.room_type in [MessageType.GROUP, MessageType.CLASS]:
                if is_guest:
                    assert_guest_messaging_allowed(db, sender_user, room=room)
                member = db.query(ChatRoomMember).filter(
                    ChatRoomMember.chat_room_id == real_room_id,
                    ChatRoomMember.user_id == sender_id
                ).first()
                if not member:
                    raise APIException(status_code=403, code="NOT_A_MEMBER", message="You are not a member of this chat")
            
            elif room.room_type == MessageType.DIRECT:
                is_direct_participant = sender_id in (room.participant1_id, room.participant2_id)
                center_user = _get_center_user() if (is_admin or is_guest) else None
                is_center = bool(center_user and is_center_room(room, center_user.id))

                if is_admin and is_center and (as_center or not is_direct_participant):
                    effective_sender_id = center_user.id
                    acted_by_user_id = sender_id
                else:
                    if not is_direct_participant:
                        raise APIException(status_code=403, code="NOT_A_PARTICIPANT", message="You are not a participant of this conversation")
                    assert_guest_messaging_allowed(db, sender_user, room=room)

        elif receiver_id:
            assert_guest_messaging_allowed(db, sender_user, target_user_id=receiver_id)
            if is_admin and as_center:
                center_user = _get_center_user()
                if receiver_id == center_user.id:
                    raise APIException(status_code=400, code="INVALID_TARGET", message="Cannot send as Center Support to Center Support")
                effective_sender_id = center_user.id
                acted_by_user_id = sender_id
            room = self._get_or_create_direct_room(db, effective_sender_id, receiver_id)
        else:
            raise APIException(status_code=400, code="INVALID_TARGET", message="Either room_id or receiver_id must be provided")
        
        # ============================================================
        # 3. TÌM TARGET RECIPIENTS (SINGLE SOURCE OF TRUTH)
        # ============================================================
        target_recipient_ids = []
        
        if room.room_type == MessageType.DIRECT:
            other_user_id = room.participant2_id if room.participant1_id == effective_sender_id else room.participant1_id
            if other_user_id:
                target_recipient_ids.append(other_user_id)
        
        elif room.room_type in [MessageType.GROUP, MessageType.CLASS]:
            members = db.query(ChatRoomMember).filter(ChatRoomMember.chat_room_id == room.id).all()
            target_recipient_ids = [m.user_id for m in members if m.user_id != effective_sender_id]

        # ============================================================
        # 4. LƯU DATABASE (Message & Recipients)
        # ============================================================
        message_db_data = {
            "sender_id": effective_sender_id,
            "acted_by_user_id": acted_by_user_id,
            "chat_room_id": room.id,
            "content": content,
            "message_type": room.room_type.value if hasattr(room.room_type, 'value') else room.room_type,
            "status": MessageStatus.SENT.value,
            "attachments": self._msg_field(message_data, 'attachments', []),
            "priority": self._msg_field(message_data, 'priority', 'normal')
        }
        new_message = self.message_repo.create(db, obj_in=message_db_data)
        
        # Add for Sender (Đã đọc)
        self.recipient_repo.create(db, obj_in={
            "message_id": new_message.id,
            "recipient_id": effective_sender_id,
            "recipient_type": "user",
            "read_at": datetime.now(timezone.utc)
        })

        # Add for Targets (Chưa đọc)
        recipient_type_str = "user" if room.room_type == MessageType.DIRECT else ("group" if room.room_type == MessageType.GROUP else "class")
        for uid in target_recipient_ids:
            self.recipient_repo.create(db, obj_in={
                "message_id": new_message.id,
                "recipient_id": uid,
                "recipient_type": recipient_type_str
            })
        
        room.last_message_at = new_message.created_at
        db.commit()

        # Load đầy đủ quan hệ để chuẩn bị trả về & gửi Notification
        new_message = db.query(Message).options(
            joinedload(Message.sender),
            joinedload(Message.acted_by),
            joinedload(Message.chat_room)
        ).filter(Message.id == new_message.id).first()
        
        # ============================================================
        # 5. WEBSOCKET BROADCAST
        # ============================================================
        payload = {
            "type": "new_message",
            "message_id": str(new_message.id),
            "sender_id": str(effective_sender_id),
            "room_id": str(room.id),
            "conversationId": str(room.id),
            "room_type": room.room_type.value if hasattr(room.room_type, 'value') else room.room_type,
            "content": content,
            "timestamp": new_message.created_at.isoformat() if new_message.created_at else datetime.now().isoformat(),
            "attachments": new_message.attachments or []
        }

        center_user = _get_center_user() if room.room_type == MessageType.DIRECT else None
        is_center = bool(center_user and is_center_room(room, center_user.id))

        if is_center and center_user:
            learner_id = (
                room.participant2_id
                if room.participant1_id == center_user.id
                else room.participant1_id
            )
            if learner_id:
                await manager.send_to_user(learner_id, payload)

            async with manager.lock:
                online_ids = list(manager.active_connections.keys())
            if online_ids:
                admin_rows = (
                    db.query(User.id)
                    .filter(
                        User.id.in_(online_ids),
                        User.role.in_(list(CENTER_ADMIN_ROLES)),
                        User.deleted_at.is_(None),
                    )
                    .all()
                )
                admin_ids = {row[0] for row in admin_rows if row[0] != learner_id}
                if admin_ids:
                    admin_payload = {
                        **payload,
                        "acted_by_user_id": str(acted_by_user_id) if acted_by_user_id else None,
                    }
                    for admin_uid in admin_ids:
                        await manager.send_to_user(admin_uid, admin_payload)
        elif room.room_type == MessageType.DIRECT:
            await manager.send_to_user(effective_sender_id, payload)
            for uid in target_recipient_ids:
                await manager.send_to_user(uid, payload)
        
        elif room.room_type in [MessageType.GROUP, MessageType.CLASS]:
            await manager.broadcast_to_room(room_id=room.id, message=payload, db_session=db)
        
        # ============================================================
        # 6. BACKGROUND NOTIFICATIONS (ĐÃ TỐI ƯU TRUY VẤN)
        # ============================================================
        if background_tasks and target_recipient_ids:
            muted_user_ids = db.query(ChatRoomMember.user_id).filter(
                ChatRoomMember.chat_room_id == room.id,
                ChatRoomMember.user_id.in_(target_recipient_ids),
                ChatRoomMember.is_muted.is_(True)
            ).all()
            
            muted_set = {m[0] for m in muted_user_ids}
            final_notify_ids = [uid for uid in target_recipient_ids if uid not in muted_set]
            
            if final_notify_ids:
                # [OPTIMIZATION]: Tận dụng new_message.sender đã joinedload ở trên
                sender_name = f"{new_message.sender.first_name} {new_message.sender.last_name}".strip() if new_message.sender else "Ai đó"
                preview_content = content[:100] + "..." if len(content) > 100 else content

                if room.room_type == MessageType.DIRECT:
                    noti_title = f"{sender_name} đã gửi tin nhắn cho bạn"
                    action_url = f"/messages/direct/{effective_sender_id}" 
                else:
                    group_name = getattr(room, 'title', 'Nhóm chat') or 'Nhóm chat'
                    noti_title = f"{sender_name} nhắn trong {group_name}"
                    action_url = f"/messages/group/{room.id}"

                for user_id_to_notify in final_notify_ids:
                    noti_data = NotificationCreate(
                        user_id=user_id_to_notify,
                        title=noti_title,
                        content=preview_content,
                        notification_type=NotificationType.MESSAGE_RECEIVED,
                        priority=NotificationPriority.NORMAL,
                        action_url=action_url,
                        data={
                            "room_id": str(room.id),
                            "message_id": str(new_message.id),
                            "sender_id": str(effective_sender_id)
                        },
                        channels=["in_app"]
                    )
                    
                    background_tasks.add_task(
                        notification_service.send_notification, 
                        db, 
                        noti_data
                    )
        
        # ============================================================
        # 7. TRẢ VỀ DỮ LIỆU CHUẨN (Explicit Validation)
        # ============================================================
        resp = MessageResponse.model_validate(new_message, from_attributes=True)
        if not is_admin:
            resp.acted_by_user_id = None
            resp.acted_by = None
        return resp
    
    def _get_or_create_direct_room(self, db: Session, sender_id: UUID, receiver_id: UUID):
        """Get or create 1-1 chat room"""
        ids = sorted([str(sender_id), str(receiver_id)])
        p1_id, p2_id = UUID(ids[0]), UUID(ids[1])
        
        room = db.query(ChatRoom).filter(
            ChatRoom.room_type == MessageType.DIRECT,
            ChatRoom.participant1_id == p1_id,
            ChatRoom.participant2_id == p2_id
        ).first()
        
        if not room:
            room_data = {
                "room_type": MessageType.DIRECT.value,
                "participant1_id": p1_id,
                "participant2_id": p2_id,
                "title": "Direct Chat",
                "created_at": datetime.utcnow(),
                "created_by": sender_id
            }
            room = self.chat_room_repo.create(db, obj_in=room_data)
            db.flush()
        
        return room
    
message_sender_service = MessageSenderService()