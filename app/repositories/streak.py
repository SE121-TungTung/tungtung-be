"""Repository layer for System-Wide Learning Streak, Tiers & Daily Activities."""
from datetime import date
from typing import Dict, List, Optional
from uuid import UUID

from sqlalchemy import desc, func
from sqlalchemy.orm import Session, joinedload

from app.models.streak import StreakTier, UserDailyActivity, UserStreak
from app.models.user import User, UserRole, UserStatus
from app.repositories.base import BaseRepository


class StreakTierRepository(BaseRepository[StreakTier]):
    def __init__(self):
        super().__init__(StreakTier)

    def list_tiers(self, db: Session, include_inactive: bool = False) -> List[StreakTier]:
        q = db.query(StreakTier).filter(StreakTier.deleted_at.is_(None))
        if not include_inactive:
            q = q.filter(StreakTier.is_active.is_(True))
        return q.order_by(StreakTier.min_days.asc(), StreakTier.display_order.asc()).all()

    def get_by_min_days(
        self, db: Session, min_days: int, exclude_id: Optional[UUID] = None
    ) -> Optional[StreakTier]:
        q = db.query(StreakTier).filter(
            StreakTier.deleted_at.is_(None),
            StreakTier.min_days == min_days,
        )
        if exclude_id is not None:
            q = q.filter(StreakTier.id != exclude_id)
        return q.first()

    def get_tier_for_streak(self, db: Session, streak_days: int) -> Optional[StreakTier]:
        if streak_days <= 0:
            return None
        return (
            db.query(StreakTier)
            .filter(
                StreakTier.deleted_at.is_(None),
                StreakTier.is_active.is_(True),
                StreakTier.min_days <= streak_days,
            )
            .order_by(StreakTier.min_days.desc())
            .first()
        )

    def get_next_tier(self, db: Session, streak_days: int) -> Optional[StreakTier]:
        return (
            db.query(StreakTier)
            .filter(
                StreakTier.deleted_at.is_(None),
                StreakTier.is_active.is_(True),
                StreakTier.min_days > max(0, streak_days),
            )
            .order_by(StreakTier.min_days.asc())
            .first()
        )


class UserDailyActivityRepository(BaseRepository[UserDailyActivity]):
    def __init__(self):
        super().__init__(UserDailyActivity)

    def get_activity(
        self,
        db: Session,
        user_id: UUID,
        activity_date: date,
        activity_type: str,
    ) -> Optional[UserDailyActivity]:
        return (
            db.query(UserDailyActivity)
            .filter(
                UserDailyActivity.user_id == user_id,
                UserDailyActivity.activity_date == activity_date,
                UserDailyActivity.activity_type == activity_type,
                UserDailyActivity.deleted_at.is_(None),
            )
            .first()
        )

    def list_by_user_date(
        self, db: Session, user_id: UUID, activity_date: date
    ) -> List[UserDailyActivity]:
        return (
            db.query(UserDailyActivity)
            .filter(
                UserDailyActivity.user_id == user_id,
                UserDailyActivity.activity_date == activity_date,
                UserDailyActivity.deleted_at.is_(None),
            )
            .all()
        )

    def list_by_user_range(
        self, db: Session, user_id: UUID, start_date: date, end_date: date
    ) -> List[UserDailyActivity]:
        return (
            db.query(UserDailyActivity)
            .filter(
                UserDailyActivity.user_id == user_id,
                UserDailyActivity.activity_date >= start_date,
                UserDailyActivity.activity_date <= end_date,
                UserDailyActivity.deleted_at.is_(None),
            )
            .order_by(UserDailyActivity.activity_date.asc())
            .all()
        )

    def get_qualifying_dates(self, db: Session, user_id: UUID) -> List[date]:
        rows = (
            db.query(UserDailyActivity.activity_date)
            .filter(
                UserDailyActivity.user_id == user_id,
                UserDailyActivity.qualifies_streak.is_(True),
                UserDailyActivity.deleted_at.is_(None),
            )
            .distinct()
            .order_by(desc(UserDailyActivity.activity_date))
            .all()
        )
        return [row.activity_date for row in rows]

    def list_by_users_range(
        self,
        db: Session,
        user_ids: List[UUID],
        start_date: date,
        end_date: date,
    ) -> List[UserDailyActivity]:
        if not user_ids:
            return []
        return (
            db.query(UserDailyActivity)
            .filter(
                UserDailyActivity.user_id.in_(user_ids),
                UserDailyActivity.activity_date >= start_date,
                UserDailyActivity.activity_date <= end_date,
                UserDailyActivity.deleted_at.is_(None),
            )
            .order_by(UserDailyActivity.activity_date.asc())
            .all()
        )


class UserStreakRepository(BaseRepository[UserStreak]):
    def __init__(self):
        super().__init__(UserStreak)

    def get_by_user_id(self, db: Session, user_id: UUID) -> Optional[UserStreak]:
        return (
            db.query(UserStreak)
            .options(joinedload(UserStreak.current_tier))
            .filter(
                UserStreak.user_id == user_id,
                UserStreak.deleted_at.is_(None),
            )
            .first()
        )

    def get_or_create(self, db: Session, user_id: UUID) -> UserStreak:
        record = self.get_by_user_id(db, user_id)
        if record:
            return record
        record = UserStreak(user_id=user_id)
        db.add(record)
        db.flush()
        return record

    def list_by_user_ids(self, db: Session, user_ids: List[UUID]) -> Dict[UUID, UserStreak]:
        if not user_ids:
            return {}
        rows = (
            db.query(UserStreak)
            .options(joinedload(UserStreak.current_tier))
            .filter(
                UserStreak.user_id.in_(user_ids),
                UserStreak.deleted_at.is_(None),
            )
            .all()
        )
        return {row.user_id: row for row in rows}

    def list_all_learner_streaks(self, db: Session) -> List[UserStreak]:
        return (
            db.query(UserStreak)
            .options(joinedload(UserStreak.current_tier))
            .join(User, User.id == UserStreak.user_id)
            .filter(
                UserStreak.deleted_at.is_(None),
                User.deleted_at.is_(None),
                User.status == UserStatus.ACTIVE,
                User.role.in_([UserRole.STUDENT, UserRole.GUEST_STUDENT]),
            )
            .all()
        )

    def find_users_needing_reminder(
        self, db: Session, yesterday: date, today: date
    ) -> List[UserStreak]:
        return (
            db.query(UserStreak)
            .join(User, User.id == UserStreak.user_id)
            .filter(
                UserStreak.deleted_at.is_(None),
                User.deleted_at.is_(None),
                User.status == UserStatus.ACTIVE,
                User.role.in_([UserRole.STUDENT, UserRole.GUEST_STUDENT]),
                UserStreak.current_streak > 0,
                UserStreak.last_active_date == yesterday,
                (
                    UserStreak.last_reminded_date.is_(None)
                    | (UserStreak.last_reminded_date < today)
                ),
            )
            .all()
        )

    def clear_tier_references(self, db: Session, tier_id: UUID) -> int:
        return (
            db.query(UserStreak)
            .filter(UserStreak.current_tier_id == tier_id)
            .update({UserStreak.current_tier_id: None}, synchronize_session=False)
        )


streak_tier_repo = StreakTierRepository()
user_daily_activity_repo = UserDailyActivityRepository()
user_streak_repo = UserStreakRepository()
