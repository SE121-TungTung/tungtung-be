"""Service layer for System-Wide Learning Streak, Tiers, Class Analytics & Reminders."""
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
import logging
from typing import Any, Dict, List, Optional, Set, Tuple
from uuid import UUID

try:
    from zoneinfo import ZoneInfo
    VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
except Exception:
    VN_TZ = timezone(timedelta(hours=7))

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.cache import cache_delete, cache_get_json, cache_set_json
from app.core.exceptions import APIException
from app.models.academic import Class, ClassEnrollment, ClassStatus, EnrollmentStatus
from app.models.audit_log import AuditAction
from app.models.notification import NotificationPriority, NotificationType
from app.models.session_attendance import ClassSession
from app.models.streak import StreakActivityType, StreakTier, UserDailyActivity, UserStreak
from app.models.system_setting import SystemSetting
from app.models.user import User, UserRole, UserStatus
from app.repositories.streak import (
    streak_tier_repo,
    user_daily_activity_repo,
    user_streak_repo,
)
from app.schemas.streak import (
    StreakAdminConfigUpdate,
    StreakTierCreate,
    StreakTierResponse,
    StreakTierUpdate,
)
from app.schemas.system.notification import NotificationCreate
from app.repositories.notification import notification_repo
from app.services.infra.websocket import websocket_manager
from app.services.system.audit_log_service import audit_service
from app.services.system.system_setting_service import system_setting_service

logger = logging.getLogger(__name__)


def get_vn_now() -> datetime:
    return datetime.now(VN_TZ)


def get_vn_today() -> date:
    return get_vn_now().date()


def to_vn_date(dt: Optional[datetime]) -> date:
    if dt is None:
        return get_vn_today()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(VN_TZ).date()


ACTIVITY_METADATA: Dict[str, Dict[str, Any]] = {
    StreakActivityType.PRONUNCIATION.value: {
        "label": "Luyện phát âm",
        "unit": "lượt",
        "description": "Số lượt luyện phát âm hoặc đánh giá phát âm AI mỗi ngày.",
        "default_enabled": True,
        "default_min": 1,
        "action_route": "/student/pronunciation",
    },
    StreakActivityType.FLASHCARD.value: {
        "label": "Ôn Flashcard",
        "unit": "thẻ",
        "description": "Số thẻ từ vựng FSRS hoặc thẻ cá nhân ôn tập mỗi ngày.",
        "default_enabled": True,
        "default_min": 5,
        "action_route": "/student/flashcards",
    },
    StreakActivityType.EXAM.value: {
        "label": "Làm đề thi",
        "unit": "bài",
        "description": "Số bài thi IELTS / bài kiểm tra nộp thành công mỗi ngày.",
        "default_enabled": True,
        "default_min": 1,
        "action_route": "/student/tests",
    },
    StreakActivityType.ADAPTIVE_QUIZ.value: {
        "label": "Đánh giá thích ứng",
        "unit": "phiên",
        "description": "Số phiên đánh giá năng lực thích ứng (CAT) hoàn thành.",
        "default_enabled": True,
        "default_min": 1,
        "action_route": "/student/adaptive-quiz",
    },
    StreakActivityType.CLASS_ATTENDANCE.value: {
        "label": "Học trên lớp",
        "unit": "buổi",
        "description": "Điểm danh có mặt hoặc đi muộn theo lịch buổi học trên lớp.",
        "default_enabled": True,
        "default_min": 1,
        "action_route": "/student/class",
    },
    StreakActivityType.MISTAKE_RETRY.value: {
        "label": "Ôn sổ tay lỗi sai",
        "unit": "câu",
        "description": "Số lỗi sai được luyện lại và đánh dấu đã hiểu.",
        "default_enabled": True,
        "default_min": 1,
        "action_route": "/student/mistakes",
    },
    StreakActivityType.POMODORO.value: {
        "label": "Tự học tập trung",
        "unit": "phút",
        "description": "Tổng số phút học tập trung qua đồng hồ Pomodoro mỗi ngày.",
        "default_enabled": True,
        "default_min": 15,
        "action_route": "/dashboard",
    },
}

ACTIVITY_ORDER: List[str] = [
    StreakActivityType.PRONUNCIATION.value,
    StreakActivityType.FLASHCARD.value,
    StreakActivityType.EXAM.value,
    StreakActivityType.CLASS_ATTENDANCE.value,
    StreakActivityType.ADAPTIVE_QUIZ.value,
    StreakActivityType.MISTAKE_RETRY.value,
    StreakActivityType.POMODORO.value,
]

WEEKDAY_LABELS = ["T2", "T3", "T4", "T5", "T6", "T7", "CN"]

LEARNER_ROLES = {UserRole.STUDENT, UserRole.GUEST_STUDENT}


class StreakService:
    """Core service quản lý Chuỗi học tập toàn hệ thống."""

    # ── Settings helpers (key-value <= 255 chars) ──────────────

    def _enabled_key(self, activity_type: str) -> str:
        return f"streak.act.{activity_type}.enabled"

    def _min_key(self, activity_type: str) -> str:
        return f"streak.act.{activity_type}.min"

    def _load_streak_settings_map(self, db: Session, use_cache: bool = True) -> Dict[str, str]:
        cache_key = "cache:streak:settings_map"
        if use_cache:
            cached = cache_get_json(cache_key)
            if isinstance(cached, dict):
                return cached
        rows = (
            db.query(SystemSetting.setting_key, SystemSetting.setting_value)
            .filter(SystemSetting.setting_key.like("streak.%"))
            .all()
        )
        settings_map = {str(k): str(v) for k, v in rows if v is not None}
        if use_cache:
            cache_set_json(cache_key, settings_map, ttl_seconds=60)
        return settings_map

    def _rule_from_map(self, settings_map: Dict[str, str], activity_type: str) -> Tuple[bool, int]:
        meta = ACTIVITY_METADATA.get(activity_type)
        if not meta:
            return False, 1
        raw_enabled = settings_map.get(
            self._enabled_key(activity_type),
            "true" if meta["default_enabled"] else "false",
        )
        enabled = str(raw_enabled).strip().lower() in ("true", "1", "yes")
        raw_min = settings_map.get(self._min_key(activity_type))
        try:
            min_count = int(raw_min) if raw_min is not None else int(meta["default_min"])
        except (TypeError, ValueError):
            min_count = int(meta["default_min"])
        return enabled, max(1, min_count)

    def _get_activity_rule(self, db: Session, activity_type: str) -> Tuple[bool, int]:
        settings_map = self._load_streak_settings_map(db)
        return self._rule_from_map(settings_map, activity_type)

    def get_config(self, db: Session, use_cache: bool = True) -> Dict[str, Any]:
        settings_map = self._load_streak_settings_map(db, use_cache=use_cache)
        activities = []
        for act_type in ACTIVITY_ORDER:
            meta = ACTIVITY_METADATA[act_type]
            enabled, min_count = self._rule_from_map(settings_map, act_type)
            activities.append(
                {
                    "activity_type": act_type,
                    "label": meta["label"],
                    "unit": meta["unit"],
                    "description": meta["description"],
                    "enabled": enabled,
                    "min_count": min_count,
                }
            )
        raw_rem_enabled = settings_map.get("streak.rem.enabled", "true")
        rem_enabled = str(raw_rem_enabled).strip().lower() in ("true", "1", "yes")
        try:
            rem_hour = int(settings_map.get("streak.rem.hour_vn", 20))
        except (TypeError, ValueError):
            rem_hour = 20
        rem_hour = max(0, min(23, rem_hour))
        return {
            "activities": activities,
            "reminder_enabled": rem_enabled,
            "reminder_hour_vn": rem_hour,
        }

    def update_config(
        self,
        db: Session,
        payload: StreakAdminConfigUpdate,
        admin_id: UUID,
    ) -> Dict[str, Any]:
        old_config = self.get_config(db)
        for item in payload.activities:
            if item.activity_type not in ACTIVITY_METADATA:
                raise APIException(
                    status_code=400,
                    code="INVALID_ACTIVITY_TYPE",
                    message=f"Loại hoạt động không hợp lệ: {item.activity_type}",
                )
            system_setting_service.set_setting(
                db,
                self._enabled_key(item.activity_type),
                "true" if item.enabled else "false",
                description=f"Enable {item.activity_type} for system streak",
            )
            system_setting_service.set_setting(
                db,
                self._min_key(item.activity_type),
                str(max(1, item.min_count)),
                description=f"Minimum count for {item.activity_type} to qualify streak",
            )

        system_setting_service.set_setting(
            db,
            "streak.rem.enabled",
            "true" if payload.reminder_enabled else "false",
            description="Enable daily streak reminder notifications",
        )
        system_setting_service.set_setting(
            db,
            "streak.rem.hour_vn",
            str(max(0, min(23, payload.reminder_hour_vn))),
            description="Hour in Asia/Ho_Chi_Minh to send daily streak reminders",
        )

        # Invalidate cached streak settings after admin update
        cache_delete("cache:streak:settings_map")

        # Re-evaluate today's activities against updated rules
        today = get_vn_today()
        today_rows = (
            db.query(UserDailyActivity)
            .filter(
                UserDailyActivity.activity_date == today,
                UserDailyActivity.deleted_at.is_(None),
            )
            .all()
        )
        affected_users: Set[UUID] = set()
        fresh_map = self._load_streak_settings_map(db, use_cache=False)
        rules_map = {
            act_type: self._rule_from_map(fresh_map, act_type)
            for act_type in ACTIVITY_ORDER
        }
        for row in today_rows:
            enabled, min_count = rules_map.get(row.activity_type, (False, 1))
            new_qual = bool(enabled and row.activity_count >= min_count)
            if row.qualifies_streak != new_qual:
                row.qualifies_streak = new_qual
                affected_users.add(row.user_id)
        db.flush()

        for uid in affected_users:
            self.recalculate_streak(db, uid, commit=False)
        db.commit()

        new_config = self.get_config(db)
        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="system_settings",
            user_id=admin_id,
            old_values={"streak_config": old_config},
            new_values={"streak_config": new_config},
        )
        return new_config

    # ── Tier management ────────────────────────────────────────

    def list_tiers(
        self, db: Session, include_inactive: bool = False
    ) -> List[StreakTier]:
        return streak_tier_repo.list_tiers(db, include_inactive=include_inactive)

    def create_tier(
        self, db: Session, payload: StreakTierCreate, admin_id: UUID
    ) -> StreakTier:
        existing = streak_tier_repo.get_by_min_days(db, payload.min_days)
        if existing:
            raise APIException(
                status_code=400,
                code="TIER_MIN_DAYS_CONFLICT",
                message=f"Đã tồn tại cấp độ với mốc {payload.min_days} ngày.",
            )
        tier = StreakTier(**payload.model_dump(), created_by=admin_id, updated_by=admin_id)
        db.add(tier)
        db.commit()
        db.refresh(tier)
        self._sync_all_user_tiers(db)
        audit_service.log(
            db=db,
            action=AuditAction.CREATE,
            table_name="streak_tiers",
            record_id=tier.id,
            user_id=admin_id,
            new_values={"name": tier.name, "min_days": tier.min_days},
        )
        return tier

    def update_tier(
        self,
        db: Session,
        tier_id: UUID,
        payload: StreakTierUpdate,
        admin_id: UUID,
    ) -> StreakTier:
        tier = streak_tier_repo.get(db, tier_id)
        if not tier:
            raise APIException(
                status_code=404,
                code="TIER_NOT_FOUND",
                message="Không tìm thấy cấp độ chuỗi.",
            )
        update_data = payload.model_dump(exclude_unset=True)
        if "min_days" in update_data:
            conflict = streak_tier_repo.get_by_min_days(
                db, update_data["min_days"], exclude_id=tier_id
            )
            if conflict:
                raise APIException(
                    status_code=400,
                    code="TIER_MIN_DAYS_CONFLICT",
                    message=f"Đã tồn tại cấp độ với mốc {update_data['min_days']} ngày.",
                )

        old_vals = {"name": tier.name, "min_days": tier.min_days, "is_active": tier.is_active}
        for field, val in update_data.items():
            setattr(tier, field, val)
        tier.updated_by = admin_id
        db.commit()
        db.refresh(tier)
        self._sync_all_user_tiers(db)
        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="streak_tiers",
            record_id=tier.id,
            user_id=admin_id,
            old_values=old_vals,
            new_values=update_data,
        )
        return tier

    def delete_tier(self, db: Session, tier_id: UUID, admin_id: UUID) -> None:
        tier = streak_tier_repo.get(db, tier_id)
        if not tier:
            raise APIException(
                status_code=404,
                code="TIER_NOT_FOUND",
                message="Không tìm thấy cấp độ chuỗi.",
            )
        tier.deleted_at = datetime.now(timezone.utc)
        tier.updated_by = admin_id
        user_streak_repo.clear_tier_references(db, tier_id)
        db.commit()
        self._sync_all_user_tiers(db)
        audit_service.log(
            db=db,
            action=AuditAction.DELETE,
            table_name="streak_tiers",
            record_id=tier.id,
            user_id=admin_id,
            old_values={"name": tier.name, "min_days": tier.min_days},
        )

    def _sync_all_user_tiers(self, db: Session) -> None:
        tiers = streak_tier_repo.list_tiers(db, include_inactive=False)
        streaks = db.query(UserStreak).filter(UserStreak.deleted_at.is_(None)).all()
        today = get_vn_today()
        yesterday = today - timedelta(days=1)

        for st in streaks:
            eff_streak = (
                st.current_streak
                if st.last_active_date and st.last_active_date >= yesterday
                else 0
            )
            matched = None
            for t in tiers:
                if t.min_days <= eff_streak:
                    matched = t
            st.current_tier_id = matched.id if matched else None
        db.commit()

    # ── Core Activity Recording & Recalculation ────────────────

    def _is_learner(self, db: Session, user_id: UUID) -> bool:
        user = (
            db.query(User.id, User.role)
            .filter(User.id == user_id, User.deleted_at.is_(None))
            .first()
        )
        if not user:
            return False
        return user.role in LEARNER_ROLES

    def record_activity(
        self,
        db: Session,
        user_id: UUID,
        activity_type: StreakActivityType | str,
        activity_date: Optional[date] = None,
        count: int = 1,
        ref_id: Optional[str] = None,
        xp: int = 0,
        auto_commit: bool = True,
        notify_milestone: bool = True,
    ) -> Optional[UserStreak]:
        act_type = (
            activity_type.value
            if isinstance(activity_type, StreakActivityType)
            else str(activity_type)
        )
        if act_type not in ACTIVITY_METADATA:
            return None
        if not self._is_learner(db, user_id):
            return None

        target_date = activity_date or get_vn_today()
        now_utc = datetime.now(timezone.utc)
        enabled, min_count = self._get_activity_rule(db, act_type)
        inc_count = max(1, int(count))

        streak_row = user_streak_repo.get_or_create(db, user_id)
        old_tier_id = streak_row.current_tier_id

        existing = user_daily_activity_repo.get_activity(
            db, user_id, target_date, act_type
        )
        ref_str = str(ref_id) if ref_id is not None else None

        if existing:
            refs = list(existing.source_refs or [])
            if ref_str and ref_str in refs:
                # Idempotent: already counted this exact source entity
                return streak_row
            if ref_str:
                refs.append(ref_str)
            existing.activity_count = max(0, existing.activity_count) + inc_count
            existing.xp_earned = max(0, existing.xp_earned) + max(0, int(xp))
            existing.source_refs = refs
            existing.last_activity_at = now_utc
            existing.qualifies_streak = bool(
                enabled and existing.activity_count >= min_count
            )
            activity_row = existing
        else:
            refs = [ref_str] if ref_str else []
            qualifies = bool(enabled and inc_count >= min_count)
            activity_row = UserDailyActivity(
                user_id=user_id,
                activity_date=target_date,
                activity_type=act_type,
                activity_count=inc_count,
                qualifies_streak=qualifies,
                xp_earned=max(0, int(xp)),
                source_refs=refs,
                first_activity_at=now_utc,
                last_activity_at=now_utc,
            )
            db.add(activity_row)

        db.flush()

        updated_streak = self.recalculate_streak(db, user_id, commit=False)
        if auto_commit:
            db.commit()
            db.refresh(updated_streak)

        if (
            notify_milestone
            and updated_streak.current_tier_id
            and updated_streak.current_tier_id != old_tier_id
        ):
            self._notify_tier_unlocked(db, user_id, updated_streak)

        return updated_streak

    def revoke_activity(
        self,
        db: Session,
        user_id: UUID,
        activity_type: StreakActivityType | str,
        activity_date: date,
        ref_id: str,
        auto_commit: bool = True,
    ) -> Optional[UserStreak]:
        act_type = (
            activity_type.value
            if isinstance(activity_type, StreakActivityType)
            else str(activity_type)
        )
        existing = user_daily_activity_repo.get_activity(
            db, user_id, activity_date, act_type
        )
        if not existing:
            return None

        refs = list(existing.source_refs or [])
        ref_str = str(ref_id)
        if ref_str not in refs:
            return None

        refs = [r for r in refs if r != ref_str]
        existing.source_refs = refs
        existing.activity_count = max(0, existing.activity_count - 1)
        enabled, min_count = self._get_activity_rule(db, act_type)
        existing.qualifies_streak = bool(
            enabled and existing.activity_count >= min_count
        )
        if existing.activity_count == 0 and not refs:
            existing.qualifies_streak = False
        db.flush()

        updated = self.recalculate_streak(db, user_id, commit=False)
        if auto_commit:
            db.commit()
            db.refresh(updated)
        return updated

    def recalculate_streak(
        self, db: Session, user_id: UUID, commit: bool = True
    ) -> UserStreak:
        streak_row = user_streak_repo.get_or_create(db, user_id)
        qualifying_dates = user_daily_activity_repo.get_qualifying_dates(db, user_id)

        if not qualifying_dates:
            streak_row.current_streak = 0
            streak_row.longest_streak = 0
            streak_row.last_active_date = None
            streak_row.streak_started_date = None
            streak_row.total_active_days = 0
            streak_row.current_tier_id = None
            if commit:
                db.commit()
                db.refresh(streak_row)
            return streak_row

        today = get_vn_today()
        yesterday = today - timedelta(days=1)
        date_set = set(qualifying_dates)

        # Current streak (effective from today or yesterday)
        current_streak = 0
        streak_started: Optional[date] = None
        if today in date_set:
            cursor = today
        elif yesterday in date_set:
            cursor = yesterday
        else:
            cursor = None

        if cursor is not None:
            while cursor in date_set:
                current_streak += 1
                streak_started = cursor
                cursor -= timedelta(days=1)

        # Longest streak across full history
        sorted_asc = sorted(date_set)
        longest_streak = 0
        temp = 0
        prev_d: Optional[date] = None
        for d in sorted_asc:
            if prev_d is None or (d - prev_d).days == 1:
                temp += 1
            else:
                temp = 1
            if temp > longest_streak:
                longest_streak = temp
            prev_d = d

        tier = streak_tier_repo.get_tier_for_streak(db, current_streak)

        streak_row.current_streak = current_streak
        streak_row.longest_streak = longest_streak
        streak_row.last_active_date = qualifying_dates[0]
        streak_row.streak_started_date = streak_started
        streak_row.total_active_days = len(date_set)
        streak_row.current_tier_id = tier.id if tier else None

        if commit:
            db.commit()
            db.refresh(streak_row)
        else:
            db.flush()
        return streak_row

    def _dispatch_notification(
        self, db: Session, noti_info: NotificationCreate
    ) -> None:
        """Lưu notification đồng bộ vào DB và đẩy WebSocket an toàn trong cả sync/async context."""
        import asyncio
        notification = notification_repo.create(db, obj_in=noti_info.model_dump())
        if "in_app" in (notification.channels or []):
            payload = {
                "type": "NEW_NOTIFICATION",
                "data": {
                    "id": str(notification.id),
                    "title": notification.title,
                    "content": notification.content,
                    "priority": notification.priority.value
                    if hasattr(notification.priority, "value")
                    else notification.priority,
                    "action_url": notification.action_url,
                },
            }
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                loop.create_task(
                    websocket_manager.send_to_user(notification.user_id, payload)
                )

    def _notify_tier_unlocked(
        self, db: Session, user_id: UUID, streak_row: UserStreak
    ) -> None:
        try:
            tier = (
                streak_tier_repo.get(db, streak_row.current_tier_id)
                if streak_row.current_tier_id
                else None
            )
            if not tier:
                return
            noti = NotificationCreate(
                user_id=user_id,
                title=f"Mở khóa cấp độ chuỗi: {tier.name}",
                content=(
                    f"Chúc mừng bạn đã đạt chuỗi {streak_row.current_streak} ngày liên tiếp "
                    f"và nhận huy hiệu \"{tier.badge_label}\" cùng khung avatar mới!"
                ),
                notification_type=NotificationType.ACHIEVEMENT,
                priority=NotificationPriority.NORMAL,
                action_url="/dashboard",
                data={
                    "tier_id": str(tier.id),
                    "tier_name": tier.name,
                    "streak_days": streak_row.current_streak,
                },
            )
            self._dispatch_notification(db, noti)
        except Exception as exc:
            logger.warning("Could not send tier unlock notification: %s", exc)

    # ── Read APIs for Student ──────────────────────────────────

    def _effective_streak(
        self, streak_row: Optional[UserStreak], today: date
    ) -> int:
        if not streak_row or not streak_row.last_active_date:
            return 0
        yesterday = today - timedelta(days=1)
        if streak_row.last_active_date < yesterday:
            return 0
        return max(0, streak_row.current_streak)

    def get_user_streak(self, db: Session, user_id: UUID) -> Dict[str, Any]:
        today = get_vn_today()
        streak_row = user_streak_repo.get_by_user_id(db, user_id)
        effective_current = self._effective_streak(streak_row, today)
        longest_streak = streak_row.longest_streak if streak_row else 0
        last_active_date = streak_row.last_active_date if streak_row else None
        streak_started_date = (
            streak_row.streak_started_date
            if streak_row and effective_current > 0
            else None
        )
        total_active_days = streak_row.total_active_days if streak_row else 0

        # Active tiers
        all_tiers = streak_tier_repo.list_tiers(db, include_inactive=False)
        current_tier: Optional[StreakTier] = None
        next_tier: Optional[StreakTier] = None
        for t in all_tiers:
            if t.min_days <= effective_current:
                current_tier = t
            elif next_tier is None:
                next_tier = t
        days_to_next = (
            max(0, next_tier.min_days - effective_current) if next_tier else None
        )

        # Month start/end & current week (Mon..Sun)
        month_start = today.replace(day=1)
        week_start = today - timedelta(days=today.weekday())
        range_start = min(month_start, week_start)
        range_end = max(today, week_start + timedelta(days=6))

        range_rows = user_daily_activity_repo.list_by_user_range(
            db, user_id, range_start, range_end
        )

        by_date: Dict[date, List[UserDailyActivity]] = {}
        for row in range_rows:
            by_date.setdefault(row.activity_date, []).append(row)

        settings_map = self._load_streak_settings_map(db)
        today_rows_map = {r.activity_type: r for r in by_date.get(today, [])}
        today_activities = []
        today_completed = False
        for act_type in ACTIVITY_ORDER:
            meta = ACTIVITY_METADATA[act_type]
            enabled, min_count = self._rule_from_map(settings_map, act_type)
            rec = today_rows_map.get(act_type)
            curr_count = rec.activity_count if rec else 0
            qualifies = bool(
                rec and rec.qualifies_streak and enabled and curr_count >= min_count
            )
            if qualifies:
                today_completed = True
            today_activities.append(
                {
                    "activity_type": act_type,
                    "label": meta["label"],
                    "unit": meta["unit"],
                    "enabled": enabled,
                    "current_count": curr_count,
                    "min_count": min_count,
                    "qualifies_streak": qualifies,
                    "xp_earned": rec.xp_earned if rec else 0,
                    "action_route": meta["action_route"],
                }
            )

        active_days_this_month = sum(
            1
            for d, rows in by_date.items()
            if d.year == today.year
            and d.month == today.month
            and any(r.qualifies_streak for r in rows)
        )

        week_overview = []
        for idx in range(7):
            d = week_start + timedelta(days=idx)
            d_rows = by_date.get(d, [])
            qual_acts = [r.activity_type for r in d_rows if r.qualifies_streak]
            if d > today:
                status = "upcoming"
            elif qual_acts:
                status = "completed"
            elif d == today:
                status = "pending"
            else:
                status = "missed"
            week_overview.append(
                {
                    "date": d,
                    "weekday_label": WEEKDAY_LABELS[idx],
                    "status": status,
                    "activities": qual_acts,
                }
            )

        cfg = self.get_config(db)

        return {
            "current_streak": effective_current,
            "longest_streak": longest_streak,
            "last_active_date": last_active_date,
            "streak_started_date": streak_started_date,
            "today_completed": today_completed,
            "active_days_this_month": active_days_this_month,
            "total_active_days": total_active_days,
            "current_tier": StreakTierResponse.model_validate(current_tier)
            if current_tier
            else None,
            "next_tier": StreakTierResponse.model_validate(next_tier)
            if next_tier
            else None,
            "days_to_next_tier": days_to_next,
            "all_tiers": [StreakTierResponse.model_validate(t) for t in all_tiers],
            "today_activities": today_activities,
            "week_overview": week_overview,
            "reminder_enabled": cfg["reminder_enabled"],
            "reminder_hour_vn": cfg["reminder_hour_vn"],
        }

    def get_legacy_pronunciation_streak_payload(
        self, db: Session, user_id: UUID
    ) -> Dict[str, Any]:
        """Tương thích ngược cho endpoint cũ GET /pronunciation/practices/streak."""
        summary = self.get_user_streak(db, user_id)
        return {
            "current_streak": summary["current_streak"],
            "longest_streak": summary["longest_streak"],
            "last_practice_date": summary["last_active_date"],
            "today_practiced": summary["today_completed"],
            "active_days_this_month": summary["active_days_this_month"],
        }

    def get_monthly_calendar(
        self, db: Session, user_id: UUID, year: int, month: int
    ) -> Dict[str, Any]:
        _, last_day = monthrange(year, month)
        start_date = date(year, month, 1)
        end_date = date(year, month, last_day)
        rows = user_daily_activity_repo.list_by_user_range(
            db, user_id, start_date, end_date
        )

        by_date: Dict[date, List[UserDailyActivity]] = {}
        for row in rows:
            if row.activity_count > 0:
                by_date.setdefault(row.activity_date, []).append(row)

        days_list = []
        active_days_count = 0
        for d in sorted(by_date.keys()):
            d_rows = by_date[d]
            qual = any(r.qualifies_streak for r in d_rows)
            if qual:
                active_days_count += 1
            activities = []
            total_cnt = 0
            for r in d_rows:
                meta = ACTIVITY_METADATA.get(
                    r.activity_type,
                    {"label": r.activity_type, "unit": "lượt"},
                )
                total_cnt += r.activity_count
                activities.append(
                    {
                        "activity_type": r.activity_type,
                        "label": meta["label"],
                        "count": r.activity_count,
                        "unit": meta["unit"],
                        "qualifies_streak": r.qualifies_streak,
                    }
                )
            days_list.append(
                {
                    "date": d,
                    "qualifies_streak": qual,
                    "total_count": total_cnt,
                    "activities": activities,
                }
            )

        return {
            "year": year,
            "month": month,
            "active_days_count": active_days_count,
            "days": days_list,
        }

    # ── Class & Center Analytics ───────────────────────────────

    def _verify_class_access(
        self, db: Session, class_id: UUID, current_user: User
    ) -> Class:
        class_obj = (
            db.query(Class)
            .filter(Class.id == class_id, Class.deleted_at.is_(None))
            .first()
        )
        if not class_obj:
            raise APIException(
                status_code=404,
                code="CLASS_NOT_FOUND",
                message="Không tìm thấy lớp học.",
            )
        if current_user.role in (UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN, UserRole.OFFICE_ADMIN):
            return class_obj
        if current_user.role in (UserRole.TEACHER, UserRole.TA):
            is_assigned = (
                class_obj.teacher_id == current_user.id
                or class_obj.substitute_teacher_id == current_user.id
                or class_obj.ta_id == current_user.id
            )
            if is_assigned:
                return class_obj
            has_session = (
                db.query(ClassSession.id)
                .filter(
                    ClassSession.class_id == class_id,
                    (ClassSession.teacher_id == current_user.id)
                    | (ClassSession.substitute_teacher_id == current_user.id),
                    ClassSession.deleted_at.is_(None),
                )
                .first()
            )
            if has_session:
                return class_obj
        raise APIException(
            status_code=403,
            code="FORBIDDEN",
            message="Bạn không có quyền xem thống kê lớp học này.",
        )

    def get_class_streak_analytics(
        self,
        db: Session,
        class_id: UUID,
        days: int,
        current_user: User,
    ) -> Dict[str, Any]:
        class_obj = self._verify_class_access(db, class_id, current_user)
        today = get_vn_today()
        start_date = today - timedelta(days=days - 1)

        enrollments = (
            db.query(ClassEnrollment, User)
            .join(User, User.id == ClassEnrollment.student_id)
            .filter(
                ClassEnrollment.class_id == class_id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
                ClassEnrollment.deleted_at.is_(None),
                User.deleted_at.is_(None),
            )
            .all()
        )
        student_ids = [u.id for _, u in enrollments]
        user_map = {u.id: u for _, u in enrollments}

        streaks_map = user_streak_repo.list_by_user_ids(db, student_ids)
        activities = user_daily_activity_repo.list_by_users_range(
            db, student_ids, start_date, today
        )
        all_tiers = streak_tier_repo.list_tiers(db, include_inactive=False)

        # Group activities by date and by user
        act_by_date: Dict[date, List[UserDailyActivity]] = {}
        act_by_user: Dict[UUID, List[UserDailyActivity]] = {}
        for act in activities:
            act_by_date.setdefault(act.activity_date, []).append(act)
            act_by_user.setdefault(act.user_id, []).append(act)

        daily_trend = []
        for offset in range(days):
            d = start_date + timedelta(days=offset)
            d_acts = act_by_date.get(d, [])
            active_uids = {a.user_id for a in d_acts if a.qualifies_streak}
            by_type: Dict[str, int] = {}
            total_act = 0
            for a in d_acts:
                by_type[a.activity_type] = by_type.get(a.activity_type, 0) + a.activity_count
                total_act += a.activity_count
            daily_trend.append(
                {
                    "date": d,
                    "active_students": len(active_uids),
                    "total_activities": total_act,
                    "by_type": by_type,
                }
            )

        # Breakdown by activity type
        type_totals: Dict[str, int] = {t: 0 for t in ACTIVITY_ORDER}
        type_users: Dict[str, Set[UUID]] = {t: set() for t in ACTIVITY_ORDER}
        for act in activities:
            if act.activity_type in type_totals and act.activity_count > 0:
                type_totals[act.activity_type] += act.activity_count
                type_users[act.activity_type].add(act.user_id)

        activity_breakdown = [
            {
                "activity_type": t,
                "label": ACTIVITY_METADATA[t]["label"],
                "total_count": type_totals[t],
                "active_students": len(type_users[t]),
            }
            for t in ACTIVITY_ORDER
        ]

        # Build student list & tier distribution
        tier_counts: Dict[Optional[UUID], int] = {t.id: 0 for t in all_tiers}
        tier_counts[None] = 0

        students_data = []
        active_today_count = 0
        keeping_streak_count = 0
        at_risk_count = 0
        streak_sum = 0
        max_streak = 0

        for uid in student_ids:
            user = user_map[uid]
            st = streaks_map.get(uid)
            eff_streak = self._effective_streak(st, today)
            today_done = bool(st and st.last_active_date == today and eff_streak > 0)

            # Determine effective tier from effective streak
            eff_tier: Optional[StreakTier] = None
            for t in all_tiers:
                if t.min_days <= eff_streak:
                    eff_tier = t

            tier_key = eff_tier.id if eff_tier else None
            tier_counts[tier_key] = tier_counts.get(tier_key, 0) + 1

            if today_done:
                risk_status = "safe"
                active_today_count += 1
            elif eff_streak > 0:
                risk_status = "warning"
                at_risk_count += 1
            else:
                risk_status = "inactive"
                at_risk_count += 1

            if eff_streak > 0:
                keeping_streak_count += 1
            streak_sum += eff_streak
            if eff_streak > max_streak:
                max_streak = eff_streak

            u_acts = act_by_user.get(uid, [])
            active_dates_in_period = {a.activity_date for a in u_acts if a.qualifies_streak}
            act_counts: Dict[str, int] = {}
            total_u_acts = 0
            for a in u_acts:
                act_counts[a.activity_type] = act_counts.get(a.activity_type, 0) + a.activity_count
                total_u_acts += a.activity_count

            students_data.append(
                {
                    "student_id": uid,
                    "full_name": user.full_name,
                    "email": user.email,
                    "avatar_url": user.avatar_url,
                    "current_streak": eff_streak,
                    "longest_streak": st.longest_streak if st else 0,
                    "last_active_date": st.last_active_date if st else None,
                    "today_completed": today_done,
                    "risk_status": risk_status,
                    "current_tier": StreakTierResponse.model_validate(eff_tier)
                    if eff_tier
                    else None,
                    "period_active_days": len(active_dates_in_period),
                    "period_total_activities": total_u_acts,
                    "activity_counts": act_counts,
                }
            )

        students_data.sort(key=lambda item: (-item["current_streak"], item["full_name"]))

        tier_distribution = [
            {
                "tier_id": None,
                "tier_name": "Chưa đạt mốc",
                "badge_color": "#94a3b8",
                "student_count": tier_counts.get(None, 0),
            }
        ]
        for t in all_tiers:
            tier_distribution.append(
                {
                    "tier_id": t.id,
                    "tier_name": t.name,
                    "badge_color": t.badge_color,
                    "student_count": tier_counts.get(t.id, 0),
                }
            )

        total_students = len(student_ids)
        return {
            "class_id": class_obj.id,
            "class_name": class_obj.name,
            "days": days,
            "summary": {
                "total_students": total_students,
                "active_today_count": active_today_count,
                "active_today_rate": round(
                    (active_today_count / total_students * 100) if total_students else 0.0,
                    1,
                ),
                "keeping_streak_count": keeping_streak_count,
                "at_risk_count": at_risk_count,
                "avg_streak": round(
                    (streak_sum / total_students) if total_students else 0.0, 1
                ),
                "max_streak": max_streak,
            },
            "daily_trend": daily_trend,
            "activity_breakdown": activity_breakdown,
            "tier_distribution": tier_distribution,
            "students": students_data,
        }

    def get_center_streak_overview(
        self, db: Session, days: int = 30
    ) -> Dict[str, Any]:
        today = get_vn_today()
        start_date = today - timedelta(days=days - 1)

        learners = (
            db.query(User.id)
            .filter(
                User.deleted_at.is_(None),
                User.status == UserStatus.ACTIVE,
                User.role.in_([UserRole.STUDENT, UserRole.GUEST_STUDENT]),
            )
            .all()
        )
        learner_ids = [r.id for r in learners]
        streaks_map = user_streak_repo.list_by_user_ids(db, learner_ids)
        all_tiers = streak_tier_repo.list_tiers(db, include_inactive=False)

        tier_counts: Dict[Optional[UUID], int] = {t.id: 0 for t in all_tiers}
        tier_counts[None] = 0

        keeping = 0
        active_today = 0
        at_risk = 0
        streak_sum = 0
        max_streak = 0

        for uid in learner_ids:
            st = streaks_map.get(uid)
            eff = self._effective_streak(st, today)
            today_done = bool(st and st.last_active_date == today and eff > 0)
            if eff > 0:
                keeping += 1
            if today_done:
                active_today += 1
            elif eff > 0:
                at_risk += 1
            streak_sum += eff
            if eff > max_streak:
                max_streak = eff

            matched: Optional[StreakTier] = None
            for t in all_tiers:
                if t.min_days <= eff:
                    matched = t
            key = matched.id if matched else None
            tier_counts[key] = tier_counts.get(key, 0) + 1

        tier_distribution = [
            {
                "tier_id": None,
                "tier_name": "Chưa đạt mốc",
                "badge_color": "#94a3b8",
                "student_count": tier_counts.get(None, 0),
            }
        ] + [
            {
                "tier_id": t.id,
                "tier_name": t.name,
                "badge_color": t.badge_color,
                "student_count": tier_counts.get(t.id, 0),
            }
            for t in all_tiers
        ]

        # Activity breakdown across center
        act_rows = (
            db.query(
                UserDailyActivity.activity_type,
                func.coalesce(func.sum(UserDailyActivity.activity_count), 0).label("total_cnt"),
                func.count(func.distinct(UserDailyActivity.user_id)).label("user_cnt"),
            )
            .filter(
                UserDailyActivity.activity_date >= start_date,
                UserDailyActivity.activity_date <= today,
                UserDailyActivity.deleted_at.is_(None),
            )
            .group_by(UserDailyActivity.activity_type)
            .all()
        )
        act_stats_map = {r.activity_type: (int(r.total_cnt), int(r.user_cnt)) for r in act_rows}
        activity_breakdown = [
            {
                "activity_type": t,
                "label": ACTIVITY_METADATA[t]["label"],
                "total_count": act_stats_map.get(t, (0, 0))[0],
                "active_students": act_stats_map.get(t, (0, 0))[1],
            }
            for t in ACTIVITY_ORDER
        ]

        # Top active classes
        classes = (
            db.query(Class)
            .filter(
                Class.deleted_at.is_(None),
                Class.status.in_([ClassStatus.ONGOING, ClassStatus.OPEN, ClassStatus.SCHEDULED]),
            )
            .all()
        )
        class_ids = [c.id for c in classes]
        enroll_rows = (
            db.query(ClassEnrollment.class_id, ClassEnrollment.student_id)
            .filter(
                ClassEnrollment.class_id.in_(class_ids) if class_ids else False,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
                ClassEnrollment.deleted_at.is_(None),
            )
            .all()
            if class_ids
            else []
        )
        students_by_class: Dict[UUID, List[UUID]] = {}
        for cid, sid in enroll_rows:
            students_by_class.setdefault(cid, []).append(sid)

        top_classes = []
        for cls in classes:
            sids = students_by_class.get(cls.id, [])
            if not sids:
                continue
            cls_active = 0
            cls_sum = 0
            for sid in sids:
                st = streaks_map.get(sid)
                eff = self._effective_streak(st, today)
                cls_sum += eff
                if st and st.last_active_date == today and eff > 0:
                    cls_active += 1
            total_cls = len(sids)
            top_classes.append(
                {
                    "class_id": cls.id,
                    "class_name": cls.name,
                    "total_students": total_cls,
                    "active_today_count": cls_active,
                    "active_today_rate": round(cls_active / total_cls * 100, 1),
                    "avg_streak": round(cls_sum / total_cls, 1),
                }
            )
        top_classes.sort(key=lambda c: (-c["active_today_rate"], -c["avg_streak"]))

        total_learners = len(learner_ids)
        return {
            "total_learners": total_learners,
            "keeping_streak_count": keeping,
            "active_today_count": active_today,
            "active_today_rate": round(
                (active_today / total_learners * 100) if total_learners else 0.0, 1
            ),
            "at_risk_count": at_risk,
            "avg_streak": round(
                (streak_sum / total_learners) if total_learners else 0.0, 1
            ),
            "max_streak": max_streak,
            "tier_distribution": tier_distribution,
            "activity_breakdown": activity_breakdown,
            "top_classes": top_classes[:10],
        }

    # ── Reminders ──────────────────────────────────────────────

    def send_daily_streak_reminders(
        self, db: Session, force: bool = False
    ) -> Dict[str, int]:
        cfg = self.get_config(db)
        if not force:
            if not cfg["reminder_enabled"]:
                return {"notified_count": 0, "checked_count": 0}
            if get_vn_now().hour < cfg["reminder_hour_vn"]:
                return {"notified_count": 0, "checked_count": 0}

        today = get_vn_today()
        yesterday = today - timedelta(days=1)
        candidates = user_streak_repo.find_users_needing_reminder(db, yesterday, today)

        notified = 0
        for st in candidates:
            try:
                noti = NotificationCreate(
                    user_id=st.user_id,
                    title=f"Giữ vững chuỗi {st.current_streak} ngày trước 23:59!",
                    content=(
                        f"Bạn đang có chuỗi {st.current_streak} ngày học liên tiếp. "
                        "Hãy hoàn thành 1 bài luyện phát âm, ôn Flashcard hoặc làm bài tập hôm nay để không bị đứt chuỗi nhé!"
                    ),
                    notification_type=NotificationType.SYSTEM_ALERT,
                    priority=NotificationPriority.HIGH,
                    action_url="/dashboard",
                    data={
                        "streak_reminder": True,
                        "current_streak": st.current_streak,
                        "date": str(today),
                    },
                )
                self._dispatch_notification(db, noti)
                st.last_reminded_date = today
                notified += 1
            except Exception as exc:
                logger.warning("Failed to send streak reminder to %s: %s", st.user_id, exc)

        if notified > 0:
            db.commit()
        return {"notified_count": notified, "checked_count": len(candidates)}

    def remind_class_at_risk_students(
        self,
        db: Session,
        class_id: UUID,
        sender_user: User,
        student_ids: Optional[List[UUID]] = None,
        custom_message: Optional[str] = None,
    ) -> Dict[str, int]:
        class_obj = self._verify_class_access(db, class_id, sender_user)
        today = get_vn_today()

        q = (
            db.query(ClassEnrollment.student_id)
            .filter(
                ClassEnrollment.class_id == class_id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
                ClassEnrollment.deleted_at.is_(None),
            )
        )
        enrolled_ids = [r.student_id for r in q.all()]
        target_ids = (
            [sid for sid in student_ids if sid in set(enrolled_ids)]
            if student_ids
            else enrolled_ids
        )
        streaks_map = user_streak_repo.list_by_user_ids(db, target_ids)

        notified = 0
        checked = 0
        for sid in target_ids:
            st = streaks_map.get(sid)
            eff = self._effective_streak(st, today)
            today_done = bool(st and st.last_active_date == today and eff > 0)
            if today_done:
                continue
            checked += 1
            # Avoid duplicate reminders in the same day when bulk reminding
            if not student_ids and st and st.last_reminded_date == today:
                continue
            try:
                default_msg = (
                    f"Giảng viên lớp {class_obj.name} nhắc bạn hoàn thành bài tập hôm nay để giữ chuỗi {eff} ngày!"
                    if eff > 0
                    else f"Giảng viên lớp {class_obj.name} nhắc bạn bắt đầu chuỗi học tập hôm nay nhé!"
                )
                noti = NotificationCreate(
                    user_id=sid,
                    title=f"Nhắc nhở học tập — {class_obj.name}",
                    content=custom_message.strip() if custom_message else default_msg,
                    notification_type=NotificationType.CLASS_ANNOUNCEMENT,
                    priority=NotificationPriority.HIGH,
                    action_url="/dashboard",
                    data={"class_id": str(class_id), "streak_reminder": True},
                )
                self._dispatch_notification(db, noti)
                if st:
                    st.last_reminded_date = today
                notified += 1
            except Exception as exc:
                logger.warning("Failed to send class reminder to %s: %s", sid, exc)

        if notified > 0:
            db.commit()
        return {"notified_count": notified, "checked_count": checked}


streak_service = StreakService()
