import math
from uuid import UUID
from typing import List, Dict, Any, Optional
from sqlalchemy.orm import Session, joinedload
from fastapi import HTTPException

from app.core.exceptions import APIException
from app.models.message import Message, ChatRoom, ChatRoomMember, MessageType
from app.models.user import User, UserRole
from app.schemas.base_schema import PaginationMetadata, PaginationResponse
from app.schemas.message.message import ConversationResponse, MessageResponse

from app.repositories.message import recipient_repository as recipient_repo
from app.schemas.system.user import UserMiniResponse
from app.services.message.center_support_service import (
    get_center_support_user,
    get_or_create_center_conversation,
    is_center_admin_role,
    is_center_room,
)

class ConversationService:
    async def get_user_conversations(
        self,
        db: Session,
        user_id: UUID
    ) -> List[ConversationResponse]:
        """
        Get all conversations of user (DIRECT + GROUP + CLASS)

        Rules:
        - GROUP/CLASS: show only if ChatRoomMember exists (hard delete)
        - DIRECT: hide if user cleared chat (last_read_at),
                show again only when new message arrives
        """

        from sqlalchemy import func, or_, and_
        from sqlalchemy.orm import aliased
        from app.models.message import MessageRecipient

        # ======================================================
        # 1. Last message per room (Postgres DISTINCT ON)
        # ======================================================
        last_msg_sub = (
            db.query(
                Message.chat_room_id,
                Message.id.label("last_msg_id"),
                Message.content.label("last_msg_content"),
                Message.sender_id.label("last_msg_sender"),
                Message.created_at.label("last_msg_time"),
            )
            .distinct(Message.chat_room_id)
            .order_by(
                Message.chat_room_id,
                Message.created_at.desc(),
            )
            .subquery()
        )

        # ======================================================
        # 2. Unread count per room
        # ======================================================
        unread_sub = (
            db.query(
                Message.chat_room_id,
                func.count(MessageRecipient.id).label("unread_count"),
            )
            .join(MessageRecipient, Message.id == MessageRecipient.message_id)
            .filter(
                MessageRecipient.recipient_id == user_id,
                MessageRecipient.read_at.is_(None),
            )
            .group_by(Message.chat_room_id)
            .subquery()
        )

        # ======================================================
        # 3. Member count (GROUP / CLASS)
        # ======================================================
        member_count_sub = (
            db.query(
                ChatRoomMember.chat_room_id,
                func.count(ChatRoomMember.user_id).label("member_count"),
            )
            .group_by(ChatRoomMember.chat_room_id)
            .subquery()
        )

        # ======================================================
        # 4. Alias
        # ======================================================
        User1 = aliased(User, name="u1")
        User2 = aliased(User, name="u2")

        # Alias member riêng cho user hiện tại
        CRM = aliased(ChatRoomMember)

        # ======================================================
        # 5. MAIN QUERY
        # ======================================================
        rows = (
            db.query(
                ChatRoom,
                last_msg_sub.c.last_msg_id,
                last_msg_sub.c.last_msg_content,
                last_msg_sub.c.last_msg_sender,
                last_msg_sub.c.last_msg_time,
                func.coalesce(unread_sub.c.unread_count, 0).label("unread_count"),
                func.coalesce(member_count_sub.c.member_count, 0).label("member_count"),
                User1,
                User2,
                CRM.last_read_at.label("member_last_read_at"),
            )
            .outerjoin(last_msg_sub, ChatRoom.id == last_msg_sub.c.chat_room_id)
            .outerjoin(unread_sub, ChatRoom.id == unread_sub.c.chat_room_id)
            .outerjoin(member_count_sub, ChatRoom.id == member_count_sub.c.chat_room_id)
            .outerjoin(User1, ChatRoom.participant1_id == User1.id)
            .outerjoin(User2, ChatRoom.participant2_id == User2.id)
            .outerjoin(
                CRM,
                and_(
                    CRM.chat_room_id == ChatRoom.id,
                    CRM.user_id == user_id,
                ),
            )
            .filter(
                ChatRoom.deleted_at.is_(None),
                ChatRoom.is_active.is_(True),
                or_(
                    # ==========================
                    # DIRECT
                    # ==========================
                    and_(
                        ChatRoom.room_type == MessageType.DIRECT,
                        or_(
                            ChatRoom.participant1_id == user_id,
                            ChatRoom.participant2_id == user_id,
                        ),
                        or_(
                            CRM.id.is_(None),
                            last_msg_sub.c.last_msg_time > CRM.last_read_at,
                        ),
                    ),
                    # ==========================
                    # GROUP / CLASS
                    # ==========================
                    and_(
                        ChatRoom.room_type != MessageType.DIRECT,
                        CRM.id.isnot(None),
                    ),
                ),
            )
            .order_by(
                ChatRoom.last_message_at.desc().nulls_last(),
                ChatRoom.created_at.desc(),
            )
            .all()
        )

        # ======================================================
        # 6. MAP RESULT → RESPONSE
        # ======================================================
        conversations: list[ConversationResponse] = []
        center_user_id = get_center_support_user(db).id

        for row in rows:
            room = row.ChatRoom

            title = room.title if room.title else "Chat room"
            avatar_url = room.avatar_url
            description = room.description
            member_count = row.member_count
            other_user_id = None
            is_center_support = False

            # ---------- DIRECT ----------
            if room.room_type == MessageType.DIRECT:
                other_user = row.u2 if room.participant1_id == user_id else row.u1
                if other_user:
                    title = f"{other_user.first_name} {other_user.last_name}"
                    avatar_url = other_user.avatar_url
                    description = None
                    other_user_id = other_user.id
                    is_center_support = other_user.id == center_user_id
                else:
                    title = "Unknown user"
                    avatar_url = None

                member_count = 2

            # ---------- LAST MESSAGE ----------
            last_message = None
            if row.last_msg_id:
                last_message = {
                    "message_id": str(row.last_msg_id),
                    "content": row.last_msg_content,
                    "sender_id": str(row.last_msg_sender),
                    "timestamp": row.last_msg_time,
                }

            conversations.append(
                ConversationResponse(
                    room_id=room.id,
                    room_type=room.room_type.value,
                    title=title or "No title",
                    other_user_id=other_user_id if room.room_type == MessageType.DIRECT else None,
                    avatar_url=avatar_url,
                    description=description,
                    member_count=member_count,
                    last_message=last_message,
                    last_message_at=room.last_message_at,
                    unread_count=row.unread_count,
                    is_center_support=is_center_support,
                )
            )

        return conversations

    async def get_center_conversations(
        self,
        db: Session,
        page: int = 1,
        limit: int = 20,
    ) -> PaginationResponse[ConversationResponse]:
        """Return all DIRECT conversations involving the shared Center Support account."""
        from sqlalchemy import func, or_
        from sqlalchemy.orm import aliased
        from app.models.message import MessageRecipient

        center_user = get_center_support_user(db)
        skip = (page - 1) * limit

        last_msg_sub = (
            db.query(
                Message.chat_room_id,
                Message.id.label("last_msg_id"),
                Message.content.label("last_msg_content"),
                Message.sender_id.label("last_msg_sender"),
                Message.created_at.label("last_msg_time"),
            )
            .distinct(Message.chat_room_id)
            .order_by(Message.chat_room_id, Message.created_at.desc())
            .subquery()
        )

        unread_sub = (
            db.query(
                Message.chat_room_id,
                func.count(MessageRecipient.id).label("unread_count"),
            )
            .join(MessageRecipient, Message.id == MessageRecipient.message_id)
            .filter(
                MessageRecipient.recipient_id == center_user.id,
                MessageRecipient.read_at.is_(None),
                MessageRecipient.deleted.is_(False),
            )
            .group_by(Message.chat_room_id)
            .subquery()
        )

        User1 = aliased(User, name="cu1")
        User2 = aliased(User, name="cu2")

        base_query = (
            db.query(
                ChatRoom,
                last_msg_sub.c.last_msg_id,
                last_msg_sub.c.last_msg_content,
                last_msg_sub.c.last_msg_sender,
                last_msg_sub.c.last_msg_time,
                func.coalesce(unread_sub.c.unread_count, 0).label("unread_count"),
                User1,
                User2,
            )
            .outerjoin(last_msg_sub, ChatRoom.id == last_msg_sub.c.chat_room_id)
            .outerjoin(unread_sub, ChatRoom.id == unread_sub.c.chat_room_id)
            .outerjoin(User1, ChatRoom.participant1_id == User1.id)
            .outerjoin(User2, ChatRoom.participant2_id == User2.id)
            .filter(
                ChatRoom.deleted_at.is_(None),
                ChatRoom.is_active.is_(True),
                ChatRoom.room_type == MessageType.DIRECT,
                or_(
                    ChatRoom.participant1_id == center_user.id,
                    ChatRoom.participant2_id == center_user.id,
                ),
            )
        )

        total = base_query.count()
        rows = (
            base_query.order_by(
                ChatRoom.last_message_at.desc().nulls_last(),
                ChatRoom.created_at.desc(),
            )
            .offset(skip)
            .limit(limit)
            .all()
        )

        conversations: list[ConversationResponse] = []
        for row in rows:
            room = row.ChatRoom
            learner = row.cu2 if room.participant1_id == center_user.id else row.cu1
            title = (
                f"{learner.first_name} {learner.last_name}".strip()
                if learner
                else "Unknown user"
            )
            last_message = (
                {
                    "message_id": str(row.last_msg_id),
                    "content": row.last_msg_content,
                    "timestamp": row.last_msg_time,
                }
                if row.last_msg_id
                else None
            )
            conversations.append(
                ConversationResponse(
                    room_id=room.id,
                    room_type=room.room_type.value,
                    title=title or "Unknown user",
                    other_user_id=learner.id if learner else None,
                    avatar_url=learner.avatar_url if learner else None,
                    member_count=2,
                    last_message=last_message,
                    last_message_at=room.last_message_at,
                    unread_count=row.unread_count,
                    is_center_support=True,
                )
            )

        return PaginationResponse(
            data=conversations,
            meta=PaginationMetadata(
                page=page,
                limit=limit,
                total=total,
                total_pages=math.ceil(total / limit) if limit > 0 else 1,
            ),
        )

    
    async def get_or_create_direct_conversation(
        self,
        db: Session,
        user_id: UUID,
        other_user_id: UUID
    ) -> Dict[str, Any]:
        """Get or create a direct conversation between two users"""
        center_user = get_center_support_user(db)
        if other_user_id == center_user.id:
            return get_or_create_center_conversation(db, learner_user_id=user_id, for_admin=False)

        # 1. Normalize & sort user ids (giữ nguyên ý tưởng ban đầu, bỏ ép kiểu thừa)
        participant_ids = sorted([user_id, other_user_id], key=lambda x: str(x))

        # 2. Try to get existing DIRECT room
        room = db.query(ChatRoom).filter(
            ChatRoom.room_type == MessageType.DIRECT,
            ChatRoom.participant1_id == participant_ids[0],
            ChatRoom.participant2_id == participant_ids[1],
            ChatRoom.deleted_at.is_(None),
            ChatRoom.is_active.is_(True)
        ).first()

        # 3. CREATE room nếu chưa tồn tại (đúng nghĩa get_or_create)
        if room is None:
            room = ChatRoom(
                room_type=MessageType.DIRECT,
                participant1_id=participant_ids[0],
                participant2_id=participant_ids[1],
                is_active=True
            )
            db.add(room)
            db.commit()
            db.refresh(room)

        # 4. Get other user info (có guard)
        other_user = db.query(User).filter(User.id == other_user_id).first()

        # 5. Get last message (CHỈ khi room đã chắc chắn tồn tại)
        last_message = db.query(Message).filter(
            Message.chat_room_id == room.id
        ).order_by(Message.created_at.desc()).first()

        # 6. Build response (không crash nếu thiếu user / message)
        return {
            "room_id": str(room.id),
            "room_type": room.room_type.value,
            "other_user_id": other_user_id,
            "is_center_support": False,
            "title": (
                f"{other_user.first_name} {other_user.last_name}"
                if other_user else "Unknown User"
            ),
            "avatar_url": getattr(other_user, "avatar_url", None) if other_user else None,
            "last_message": {
                "message_id": str(last_message.id),
                "content": last_message.content,
                "timestamp": last_message.created_at.isoformat()
            } if last_message else None
        }

    
    async def get_chat_history(
        self, 
        db: Session, 
        room_id: UUID, 
        current_user_id: UUID, 
        page: int = 1,     
        limit: int = 50,
        current_user_role: Optional[UserRole | str] = None,
    ) -> PaginationResponse[MessageResponse]: 
        
        skip = (page - 1) * limit
        is_admin = is_center_admin_role(current_user_role)
        
        # =====================
        # 1. TÌM PHÒNG & KIỂM TRA QUYỀN
        # =====================
        room = db.query(ChatRoom).filter(
            ChatRoom.id == room_id,
            ChatRoom.deleted_at.is_(None),
            ChatRoom.is_active.is_(True)
        ).first()

        if not room:
            raise APIException(status_code=404, code="ROOM_NOT_FOUND", message="Room not found")

        member = None
        status_user_id = current_user_id
        is_guest = current_user_role in (UserRole.GUEST, UserRole.GUEST_STUDENT) or str(
            getattr(current_user_role, "value", current_user_role)
        ) in ("guest", "guest_student")
        if room.room_type == MessageType.DIRECT:
            center_user = get_center_support_user(db)
            is_center = is_center_room(room, center_user.id)
            if is_guest and not is_center:
                raise APIException(
                    status_code=403,
                    code="GUEST_MESSAGING_CENTER_ONLY",
                    message="Tài khoản trải nghiệm chỉ có thể nhắn tin trực tiếp với Trung tâm Anh ngữ TungTung.",
                )
            is_participant = current_user_id in [room.participant1_id, room.participant2_id]
            if not is_participant and not (is_center and is_admin):
                raise APIException(status_code=403, code="ACCESS_DENIED", message="Access denied")
            if is_center and is_admin and not is_participant:
                status_user_id = center_user.id

            member = db.query(ChatRoomMember).filter(
                ChatRoomMember.chat_room_id == room_id,
                ChatRoomMember.user_id == status_user_id
            ).first()
        else:
            if is_guest:
                raise APIException(
                    status_code=403,
                    code="GUEST_MESSAGING_CENTER_ONLY",
                    message="Tài khoản trải nghiệm chỉ có thể nhắn tin trực tiếp với Trung tâm Anh ngữ TungTung.",
                )
            member = db.query(ChatRoomMember).filter(
                ChatRoomMember.chat_room_id == room_id,
                ChatRoomMember.user_id == current_user_id
            ).first()

            if not member:
                raise APIException(status_code=403, code="ACCESS_DENIED", message="Access denied")

        # =====================
        # 2. XÂY DỰNG QUERY & METADATA PHÂN TRANG
        # =====================
        query = db.query(Message).options(
            joinedload(Message.sender),
            joinedload(Message.acted_by),
        ).filter(
            Message.chat_room_id == room_id
        )

        if member and member.last_cleared_at:
            query = query.filter(
                Message.created_at > member.last_cleared_at
            )
        
        total = query.count()
        meta = PaginationMetadata(
            page=page,
            limit=limit,
            total=total,
            total_pages=math.ceil(total / limit) if limit > 0 else 1
        )

        # Lấy tin nhắn mới nhất xếp trước (Giúp lấy đúng 50 tin nhắn gần nhất)
        messages_db = (
            query
            .order_by(Message.created_at.desc())
            .offset(skip)
            .limit(limit)
            .all()
        )

        if not messages_db:
            return PaginationResponse(data=[], meta=meta)

        # =====================
        # 3. LẤY TRẠNG THÁI (READ/STARRED/DELETED) & ÉP KIỂU
        # =====================
        message_ids = [msg.id for msg in messages_db]
        
        # Giả định recipient_repo của bạn có hàm này
        sparse_statuses = recipient_repo.get_statuses_for_user(
            db, status_user_id, message_ids
        )

        results = []
        for msg in messages_db:
            status = sparse_statuses.get(msg.id, {})

            # ⬅️ ĐÂY LÀ NƠI XỬ LÝ "CLEAR HISTORY": Ẩn tin nhắn mà user đã xóa
            if status.get("deleted"):
                continue

            # Map thủ công các trường sang Pydantic Model
            sender_mini = None
            if msg.sender:
                sender_mini = UserMiniResponse(
                    id=msg.sender.id,
                    full_name=f"{msg.sender.first_name} {msg.sender.last_name}",
                    email=msg.sender.email,
                    avatar_url=msg.sender.avatar_url
                )

            acted_by_mini = None
            if is_admin and msg.acted_by:
                acted_by_mini = UserMiniResponse(
                    id=msg.acted_by.id,
                    full_name=f"{msg.acted_by.first_name} {msg.acted_by.last_name}",
                    email=msg.acted_by.email,
                    avatar_url=msg.acted_by.avatar_url,
                )

            msg_resp = MessageResponse(
                id=msg.id,
                sender_id=msg.sender_id,
                acted_by_user_id=msg.acted_by_user_id if is_admin else None,
                chat_room_id=msg.chat_room_id,
                sender=sender_mini,
                acted_by=acted_by_mini,
                
                message_type=msg.message_type.value if hasattr(msg.message_type, 'value') else msg.message_type,
                content=msg.content,
                attachments=msg.attachments or [],
                priority=msg.priority.value if hasattr(msg.priority, 'value') else msg.priority,
                status=msg.status.value if hasattr(msg.status, 'value') else msg.status,
                created_at=msg.created_at,
                updated_at=msg.updated_at,
                
                # Các cờ phụ trợ UI
                is_read=status.get("read_at") is not None,
                is_starred=status.get("starred", False),
                is_edited=(msg.updated_at != msg.created_at)
            )
            
            results.append(msg_resp)

        results.reverse()

        return PaginationResponse(
            data=results,
            meta=meta
        )
    
message_conversation_service = ConversationService()