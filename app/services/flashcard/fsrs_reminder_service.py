"""Daily FSRS flashcard reminder worker (08:00 and 20:00 Asia/Ho_Chi_Minh).

Sends in-app + WebSocket notifications to students who have due or requeued
flashcards, deduplicated per (date_vn, slot, user_id) via Redis with a safe
in-memory fallback when Redis is unavailable.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Set
from uuid import UUID

from sqlalchemy.orm import Session

try:
    from zoneinfo import ZoneInfo

    _VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
except Exception:  # pragma: no cover - fallback when tzdata is absent on minimal Windows
    _VN_TZ = timezone(timedelta(hours=7))

from app.core.redis import redis_manager
from app.models.notification import NotificationPriority, NotificationType
from app.repositories.flashcard import flashcard_review_repo
from app.schemas.system.notification import NotificationCreate
from app.services.system.notification_service import notification_service

logger = logging.getLogger(__name__)

DEDUPE_TTL_SECONDS = 86400
_memory_lock = threading.Lock()
_memory_sent_keys: Set[str] = set()


def get_vn_now(now_vn: Optional[datetime] = None) -> datetime:
    if now_vn is None:
        return datetime.now(_VN_TZ)
    if now_vn.tzinfo is None:
        return now_vn.replace(tzinfo=_VN_TZ)
    return now_vn.astimezone(_VN_TZ)


def get_reminder_slot(now_vn: datetime, force: bool = False) -> Optional[str]:
    """Return '08' (08:00–09:59 VN), '20' (20:00–21:59 VN), or None."""
    if force:
        if 8 <= now_vn.hour < 10:
            return "08"
        if 20 <= now_vn.hour < 22:
            return "20"
        return f"force-{now_vn.hour:02d}"
    if 8 <= now_vn.hour < 10:
        return "08"
    if 20 <= now_vn.hour < 22:
        return "20"
    return None


def _build_dedupe_key(date_str: str, slot: str, user_id: UUID) -> str:
    return f"fsrs:reminder:{date_str}:{slot}:{user_id}"


def _get_redis_client():
    return getattr(redis_manager, "redis_client", None) or getattr(redis_manager, "client", None)


def _mark_if_not_sent(dedupe_key: str) -> bool:
    """Return True if caller won the dedupe slot (first send), False if already sent."""
    redis_client = _get_redis_client()
    if redis_client is not None:
        try:
            res = redis_client.set(dedupe_key, "1", ex=DEDUPE_TTL_SECONDS, nx=True)
            if asyncio.iscoroutine(res):
                res.close()
            else:
                return bool(res)
        except Exception as exc:
            logger.warning("Redis dedupe failed for %s: %s; using in-memory fallback", dedupe_key, exc)

    with _memory_lock:
        if dedupe_key in _memory_sent_keys:
            return False
        if len(_memory_sent_keys) > 50000:
            _memory_sent_keys.clear()
        _memory_sent_keys.add(dedupe_key)
        return True


async def _mark_if_not_sent_async(dedupe_key: str) -> bool:
    """Async Redis SET NX EX dedupe with in-memory fallback."""
    redis_client = _get_redis_client()
    if redis_client is not None:
        try:
            res = redis_client.set(dedupe_key, "1", ex=DEDUPE_TTL_SECONDS, nx=True)
            if asyncio.iscoroutine(res):
                res = await res
            return bool(res)
        except Exception as exc:
            logger.warning("Async Redis dedupe failed for %s: %s; using in-memory fallback", dedupe_key, exc)

    with _memory_lock:
        if dedupe_key in _memory_sent_keys:
            return False
        if len(_memory_sent_keys) > 50000:
            _memory_sent_keys.clear()
        _memory_sent_keys.add(dedupe_key)
        return True


def _unmark_sent(dedupe_key: str) -> None:
    redis_client = _get_redis_client()
    if redis_client is not None:
        try:
            res = redis_client.delete(dedupe_key)
            if asyncio.iscoroutine(res):
                res.close()
        except Exception:
            pass
    with _memory_lock:
        _memory_sent_keys.discard(dedupe_key)


async def _unmark_sent_async(dedupe_key: str) -> None:
    redis_client = _get_redis_client()
    if redis_client is not None:
        try:
            res = redis_client.delete(dedupe_key)
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            pass
    with _memory_lock:
        _memory_sent_keys.discard(dedupe_key)


def _clear_memory_dedupe() -> None:
    """Test helper to clear in-memory dedupe set."""
    with _memory_lock:
        _memory_sent_keys.clear()


def _dispatch_notification(db: Session, noti: NotificationCreate) -> None:
    """Persist in-app notification and push WebSocket via NotificationService (sync)."""
    notification_service.send_notification_sync(db=db, noti_info=noti)


async def _dispatch_notification_async(db: Session, noti: NotificationCreate) -> None:
    """Persist in-app notification and push WebSocket via NotificationService (async)."""
    await notification_service.send_notification(db=db, noti_info=noti)


def send_daily_fsrs_reminders(
    db: Session,
    now_vn: Optional[datetime] = None,
    force: bool = False,
) -> Dict[str, int]:
    """Check due/requeued flashcards and send reminders at 08:00 & 20:00 VN."""
    current_vn = get_vn_now(now_vn)
    slot = get_reminder_slot(current_vn, force=force)
    if slot is None:
        return {"checked_count": 0, "notified_count": 0, "skipped_dedupe": 0}

    now_utc = current_vn.astimezone(timezone.utc)
    date_str = current_vn.date().isoformat()
    candidates = flashcard_review_repo.get_users_with_due_cards(db, now=now_utc)

    notified = 0
    skipped = 0
    for user_id, due_count in candidates:
        if due_count <= 0:
            continue
        dedupe_key = _build_dedupe_key(date_str, slot, user_id)
        if not _mark_if_not_sent(dedupe_key):
            skipped += 1
            continue
        try:
            noti = NotificationCreate(
                user_id=user_id,
                title=f"Bạn có {due_count} thẻ từ sắp quên cần ôn hôm nay",
                content=(
                    f"Hiện có {due_count} từ vựng đến hạn ôn để giữ trí nhớ bền vững. "
                    "Chỉ mất khoảng 3–5 phút luyện câu hỏi nhanh!"
                ),
                notification_type=NotificationType.SYSTEM_ALERT,
                priority=NotificationPriority.NORMAL,
                action_url="/student/flashcards",
                data={
                    "fsrs_reminder": True,
                    "due_count": due_count,
                    "slot": slot,
                    "date": date_str,
                },
            )
            _dispatch_notification(db, noti)
            notified += 1
        except Exception as exc:
            _unmark_sent(dedupe_key)
            logger.warning("Failed to send FSRS reminder to %s: %s", user_id, exc)

    return {
        "checked_count": len(candidates),
        "notified_count": notified,
        "skipped_dedupe": skipped,
    }


async def send_daily_fsrs_reminders_async(
    db: Session,
    now_vn: Optional[datetime] = None,
    force: bool = False,
) -> Dict[str, int]:
    """Async variant using real async Redis SET NX EX dedupe."""
    current_vn = get_vn_now(now_vn)
    slot = get_reminder_slot(current_vn, force=force)
    if slot is None:
        return {"checked_count": 0, "notified_count": 0, "skipped_dedupe": 0}

    now_utc = current_vn.astimezone(timezone.utc)
    date_str = current_vn.date().isoformat()
    candidates = flashcard_review_repo.get_users_with_due_cards(db, now=now_utc)

    notified = 0
    skipped = 0
    for user_id, due_count in candidates:
        if due_count <= 0:
            continue
        dedupe_key = _build_dedupe_key(date_str, slot, user_id)
        if not await _mark_if_not_sent_async(dedupe_key):
            skipped += 1
            continue
        try:
            noti = NotificationCreate(
                user_id=user_id,
                title=f"Bạn có {due_count} thẻ từ sắp quên cần ôn hôm nay",
                content=(
                    f"Hiện có {due_count} từ vựng đến hạn ôn để giữ trí nhớ bền vững. "
                    "Chỉ mất khoảng 3–5 phút luyện câu hỏi nhanh!"
                ),
                notification_type=NotificationType.SYSTEM_ALERT,
                priority=NotificationPriority.NORMAL,
                action_url="/student/flashcards",
                data={
                    "fsrs_reminder": True,
                    "due_count": due_count,
                    "slot": slot,
                    "date": date_str,
                },
            )
            await _dispatch_notification_async(db, noti)
            notified += 1
        except Exception as exc:
            await _unmark_sent_async(dedupe_key)
            logger.warning("Failed to send FSRS reminder to %s: %s", user_id, exc)

    return {
        "checked_count": len(candidates),
        "notified_count": notified,
        "skipped_dedupe": skipped,
    }
