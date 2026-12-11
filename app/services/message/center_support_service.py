"""Shared Center Support (Fanpage) messaging service and auto-welcome configuration."""

from datetime import datetime, timezone
from typing import Any, Dict, Optional
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.exceptions import APIException
from app.models.message import (
    ChatRoom,
    Message,
    MessageRecipient,
    MessageStatus,
    MessageType,
    RecipientType,
)
from app.models.user import User, UserRole, UserStatus
from app.services.system.system_setting_service import system_setting_service

CENTER_ADMIN_ROLES = {
    UserRole.OFFICE_ADMIN,
    UserRole.CENTER_ADMIN,
    UserRole.SYSTEM_ADMIN,
}

CENTER_SUPPORT_EMAIL = "support@tungtung.edu.vn"
CENTER_SUPPORT_SETTING_KEY = "messaging.center_support_user_id"
CENTER_WELCOME_ENABLED_KEY = "messaging.center_welcome_enabled"
CENTER_WELCOME_MESSAGE_KEY = "messaging.center_welcome_message"

DEFAULT_WELCOME_MESSAGE = (
    "Chào bạn! Cảm ơn bạn đã liên hệ Trung tâm Anh ngữ TungTung. "
    "Bạn đang quan tâm đến khóa học IELTS hay cần tư vấn lộ trình học nào ạ?"
)


def is_center_admin_role(role: Optional[UserRole | str]) -> bool:
    """Return True if the role belongs to CENTER_ADMIN_ROLES."""
    if role is None:
        return False
    if isinstance(role, UserRole):
        return role in CENTER_ADMIN_ROLES
    try:
        return UserRole(str(role)) in CENTER_ADMIN_ROLES
    except ValueError:
        return False


def get_center_support_user(db: Session) -> User:
    """Resolve (or lazily create once) the shared Center Support virtual user."""
    setting_val = system_setting_service.get_setting(db, CENTER_SUPPORT_SETTING_KEY)
    if setting_val:
        try:
            center_uid = UUID(setting_val.strip())
            user = (
                db.query(User)
                .filter(User.id == center_uid, User.deleted_at.is_(None))
                .first()
            )
            if user:
                return user
        except ValueError:
            pass

    user = (
        db.query(User)
        .filter(
            func.lower(User.email) == CENTER_SUPPORT_EMAIL,
            User.deleted_at.is_(None),
        )
        .first()
    )
    if user:
        system_setting_service.set_setting(
            db,
            CENTER_SUPPORT_SETTING_KEY,
            str(user.id),
            description="Center Support Fanpage virtual user ID",
        )
        return user

    user = User(
        email=CENTER_SUPPORT_EMAIL,
        password_hash=None,
        auth_provider="system",
        role=UserRole.OFFICE_ADMIN,
        status=UserStatus.ACTIVE,
        first_name="Trung tâm Anh ngữ",
        last_name="TungTung",
        is_first_login=False,
        must_change_password=False,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    system_setting_service.set_setting(
        db,
        CENTER_SUPPORT_SETTING_KEY,
        str(user.id),
        description="Center Support Fanpage virtual user ID",
    )
    return user


def get_welcome_config(db: Session) -> Dict[str, Any]:
    """Read Center Support auto-welcome configuration from system_settings."""
    enabled_raw = system_setting_service.get_setting(db, CENTER_WELCOME_ENABLED_KEY)
    enabled = (
        True
        if enabled_raw is None
        else enabled_raw.strip().lower() in ("true", "1", "yes", "on")
    )
    message = system_setting_service.get_setting(db, CENTER_WELCOME_MESSAGE_KEY)
    if message is None:
        message = DEFAULT_WELCOME_MESSAGE
    return {"enabled": enabled, "message": message}


def update_welcome_config(db: Session, enabled: bool, message: str) -> Dict[str, Any]:
    """Persist Center Support auto-welcome configuration to system_settings."""
    cleaned_message = message.strip()
    if not cleaned_message:
        raise APIException(
            status_code=400,
            code="INVALID_WELCOME_MESSAGE",
            message="Nội dung tin nhắn chào mừng không được để trống.",
        )
    system_setting_service.set_setting(
        db,
        CENTER_WELCOME_ENABLED_KEY,
        "true" if enabled else "false",
        description="Enable auto-welcome message for new Center Support rooms",
    )
    system_setting_service.set_setting(
        db,
        CENTER_WELCOME_MESSAGE_KEY,
        cleaned_message,
        description="Center Support auto-welcome message text",
    )
    return {"enabled": enabled, "message": cleaned_message}


def is_center_room(room: Optional[ChatRoom], center_user_id: UUID) -> bool:
    """Check whether a ChatRoom is a DIRECT Center Support conversation."""
    return bool(
        room is not None
        and room.room_type == MessageType.DIRECT
        and (
            room.participant1_id == center_user_id
            or room.participant2_id == center_user_id
        )
    )


def assert_guest_messaging_allowed(
    db: Session,
    current_user: Optional[User],
    target_user_id: Optional[UUID] = None,
    room: Optional[ChatRoom] = None,
) -> None:
    """Restrict GUEST / GUEST_STUDENT accounts to direct chat with Center Support only."""
    if current_user is None or current_user.role not in (
        UserRole.GUEST,
        UserRole.GUEST_STUDENT,
    ):
        return

    center_user = get_center_support_user(db)

    if room is not None:
        if not is_center_room(room, center_user.id) or current_user.id not in (
            room.participant1_id,
            room.participant2_id,
        ):
            raise APIException(
                status_code=403,
                code="GUEST_MESSAGING_CENTER_ONLY",
                message="Tài khoản trải nghiệm chỉ có thể nhắn tin trực tiếp với Trung tâm Anh ngữ TungTung.",
            )

    if target_user_id is not None and target_user_id != center_user.id:
        raise APIException(
            status_code=403,
            code="GUEST_MESSAGING_CENTER_ONLY",
            message="Tài khoản trải nghiệm chỉ có thể nhắn tin trực tiếp với Trung tâm Anh ngữ TungTung.",
        )


def get_or_create_center_conversation(
    db: Session,
    learner_user_id: UUID,
    for_admin: bool = False,
) -> Dict[str, Any]:
    """Get or create the unique DIRECT ChatRoom between Center Support and a learner."""
    center_user = get_center_support_user(db)
    if learner_user_id == center_user.id:
        raise APIException(
            status_code=400,
            code="INVALID_CONVERSATION",
            message="Không thể tự tạo hội thoại với tài khoản hỗ trợ.",
        )

    p1_id, p2_id = sorted([center_user.id, learner_user_id], key=lambda x: str(x))

    room = (
        db.query(ChatRoom)
        .filter(
            ChatRoom.room_type == MessageType.DIRECT,
            ChatRoom.participant1_id == p1_id,
            ChatRoom.participant2_id == p2_id,
            ChatRoom.deleted_at.is_(None),
            ChatRoom.is_active.is_(True),
        )
        .first()
    )

    if room is None:
        now = datetime.now(timezone.utc)
        room = ChatRoom(
            room_type=MessageType.DIRECT,
            participant1_id=p1_id,
            participant2_id=p2_id,
            title="Trung tâm Anh ngữ TungTung",
            is_active=True,
            created_by=learner_user_id,
        )
        db.add(room)
        db.flush()

        welcome_cfg = get_welcome_config(db)
        welcome_text = (welcome_cfg.get("message") or "").strip()
        if welcome_cfg.get("enabled") and welcome_text:
            welcome_msg = Message(
                sender_id=center_user.id,
                chat_room_id=room.id,
                content=welcome_text,
                message_type=MessageType.DIRECT,
                status=MessageStatus.SENT,
            )
            db.add(welcome_msg)
            db.flush()

            db.add(
                MessageRecipient(
                    message_id=welcome_msg.id,
                    recipient_id=center_user.id,
                    recipient_type=RecipientType.USER,
                    read_at=now,
                )
            )
            db.add(
                MessageRecipient(
                    message_id=welcome_msg.id,
                    recipient_id=learner_user_id,
                    recipient_type=RecipientType.USER,
                    read_at=None,
                )
            )
            room.last_message_at = welcome_msg.created_at or now

        db.commit()
        db.refresh(room)

    last_message = (
        db.query(Message)
        .filter(Message.chat_room_id == room.id)
        .order_by(Message.created_at.desc())
        .first()
    )

    viewer_recipient_id = center_user.id if for_admin else learner_user_id
    unread_count = (
        db.query(func.count(MessageRecipient.id))
        .join(Message, Message.id == MessageRecipient.message_id)
        .filter(
            Message.chat_room_id == room.id,
            MessageRecipient.recipient_id == viewer_recipient_id,
            MessageRecipient.read_at.is_(None),
            MessageRecipient.deleted.is_(False),
        )
        .scalar()
        or 0
    )

    other_user = (
        db.query(User).filter(User.id == learner_user_id).first()
        if for_admin
        else center_user
    )
    if other_user:
        title = f"{other_user.first_name} {other_user.last_name}".strip()
        avatar_url = other_user.avatar_url
        other_uid = other_user.id
    else:
        title = "Unknown User"
        avatar_url = None
        other_uid = learner_user_id if for_admin else center_user.id

    return {
        "room_id": room.id,
        "room_type": room.room_type.value if hasattr(room.room_type, "value") else str(room.room_type),
        "title": title,
        "other_user_id": other_uid,
        "avatar_url": avatar_url,
        "member_count": 2,
        "unread_count": int(unread_count),
        "is_center_support": True,
        "last_message_at": room.last_message_at,
        "last_message": {
            "message_id": last_message.id,
            "content": last_message.content,
            "timestamp": last_message.created_at,
        }
        if last_message
        else None,
    }
