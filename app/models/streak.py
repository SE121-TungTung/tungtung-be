"""Models for System-Wide Learning Streak, Tiers & Daily Activities."""
import enum
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class StreakActivityType(str, enum.Enum):
    """Các loại hoạt động được tính vào chuỗi học tập toàn hệ thống."""

    PRONUNCIATION = "pronunciation"
    FLASHCARD = "flashcard"
    EXAM = "exam"
    ADAPTIVE_QUIZ = "adaptive_quiz"
    CLASS_ATTENDANCE = "class_attendance"
    MISTAKE_RETRY = "mistake_retry"
    POMODORO = "pomodoro"


class StreakTier(BaseModel):
    """Cấp độ chuỗi học tập, huy hiệu và khung avatar do Center Admin cấu hình."""

    __tablename__ = "streak_tiers"
    __table_args__ = (
        CheckConstraint("min_days >= 1", name="ck_streak_tiers_min_days_positive"),
        Index(
            "uq_streak_tiers_min_days_active",
            "min_days",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "idx_streak_tiers_active_days",
            "is_active",
            "min_days",
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    name = Column(String(100), nullable=False)
    min_days = Column(Integer, nullable=False)
    badge_label = Column(String(100), nullable=False)
    badge_icon_key = Column(String(50), nullable=False, default="flame")
    badge_image_url = Column(String(500), nullable=True)
    badge_color = Column(String(30), nullable=False, default="#d62839")

    avatar_frame_style = Column(String(50), nullable=False, default="cyan_ring")
    avatar_frame_color = Column(String(30), nullable=False, default="#4ba3c3")
    avatar_frame_image_url = Column(String(500), nullable=True)

    description = Column(Text, nullable=True)
    display_order = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True)


class UserDailyActivity(BaseModel):
    """Nhật ký tổng hợp hoạt động học tập theo ngày (UTC+7) và loại hoạt động."""

    __tablename__ = "user_daily_activities"
    __table_args__ = (
        CheckConstraint("activity_count >= 0", name="ck_user_daily_activity_count_non_neg"),
        Index(
            "uq_user_daily_activity_active",
            "user_id",
            "activity_date",
            "activity_type",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "idx_user_daily_activity_user_date",
            "user_id",
            "activity_date",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "idx_user_daily_activity_date_type",
            "activity_date",
            "activity_type",
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    user_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    activity_date = Column(Date, nullable=False)
    activity_type = Column(String(40), nullable=False)
    activity_count = Column(Integer, nullable=False, default=1)
    qualifies_streak = Column(Boolean, nullable=False, default=True)
    xp_earned = Column(Integer, nullable=False, default=0)
    source_refs = Column(JSONB, nullable=False, default=list)
    first_activity_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    last_activity_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    user = relationship("User", foreign_keys=[user_id])


class UserStreak(BaseModel):
    """Trạng thái chuỗi học tập tổng hợp 1-1 theo user_id để truy vấn O(1)."""

    __tablename__ = "user_streaks"
    __table_args__ = (
        CheckConstraint("current_streak >= 0", name="ck_user_streaks_current_non_neg"),
        CheckConstraint("longest_streak >= 0", name="ck_user_streaks_longest_non_neg"),
        Index("idx_user_streaks_last_active", "last_active_date"),
        Index("idx_user_streaks_tier_id", "current_tier_id"),
    )

    user_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    current_streak = Column(Integer, nullable=False, default=0)
    longest_streak = Column(Integer, nullable=False, default=0)
    last_active_date = Column(Date, nullable=True)
    streak_started_date = Column(Date, nullable=True)
    total_active_days = Column(Integer, nullable=False, default=0)
    current_tier_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("streak_tiers.id", ondelete="SET NULL"),
        nullable=True,
    )
    last_reminded_date = Column(Date, nullable=True)
    timezone = Column(String(50), nullable=False, default="Asia/Ho_Chi_Minh")

    user = relationship("User", foreign_keys=[user_id])
    current_tier = relationship("StreakTier", foreign_keys=[current_tier_id])
