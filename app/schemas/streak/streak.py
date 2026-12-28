"""Pydantic v2 schemas for System-Wide Learning Streak, Tiers & Class Analytics."""
from datetime import date
from typing import Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class StreakTierBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    min_days: int = Field(..., ge=1, le=3650)
    badge_label: str = Field(..., min_length=1, max_length=100)
    badge_icon_key: str = Field("flame", min_length=1, max_length=50)
    badge_image_url: Optional[str] = Field(None, max_length=500)
    badge_color: str = Field("#d62839", min_length=3, max_length=30)
    avatar_frame_style: str = Field("cyan_ring", min_length=1, max_length=50)
    avatar_frame_color: str = Field("#4ba3c3", min_length=3, max_length=30)
    avatar_frame_image_url: Optional[str] = Field(None, max_length=500)
    description: Optional[str] = None
    display_order: int = Field(0, ge=0, le=1000)
    is_active: bool = True


class StreakTierCreate(StreakTierBase):
    pass


class StreakTierUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    min_days: Optional[int] = Field(None, ge=1, le=3650)
    badge_label: Optional[str] = Field(None, min_length=1, max_length=100)
    badge_icon_key: Optional[str] = Field(None, min_length=1, max_length=50)
    badge_image_url: Optional[str] = Field(None, max_length=500)
    badge_color: Optional[str] = Field(None, min_length=3, max_length=30)
    avatar_frame_style: Optional[str] = Field(None, min_length=1, max_length=50)
    avatar_frame_color: Optional[str] = Field(None, min_length=3, max_length=30)
    avatar_frame_image_url: Optional[str] = Field(None, max_length=500)
    description: Optional[str] = None
    display_order: Optional[int] = Field(None, ge=0, le=1000)
    is_active: Optional[bool] = None


class StreakTierResponse(StreakTierBase):
    model_config = ConfigDict(from_attributes=True)
    id: UUID


class TodayActivityProgress(BaseModel):
    activity_type: str
    label: str
    unit: str
    enabled: bool
    current_count: int
    min_count: int
    qualifies_streak: bool
    xp_earned: int = 0
    action_route: str


class WeekDayStreakItem(BaseModel):
    date: date
    weekday_label: str
    status: str  # completed | missed | pending | upcoming
    activities: List[str] = Field(default_factory=list)


class SystemStreakSummaryResponse(BaseModel):
    current_streak: int
    longest_streak: int
    last_active_date: Optional[date] = None
    streak_started_date: Optional[date] = None
    today_completed: bool
    active_days_this_month: int
    total_active_days: int
    current_tier: Optional[StreakTierResponse] = None
    next_tier: Optional[StreakTierResponse] = None
    days_to_next_tier: Optional[int] = None
    all_tiers: List[StreakTierResponse] = Field(default_factory=list)
    today_activities: List[TodayActivityProgress] = Field(default_factory=list)
    week_overview: List[WeekDayStreakItem] = Field(default_factory=list)
    reminder_enabled: bool = True
    reminder_hour_vn: int = 20


class CalendarActivityDetail(BaseModel):
    activity_type: str
    label: str
    count: int
    unit: str
    qualifies_streak: bool


class StreakCalendarDay(BaseModel):
    date: date
    qualifies_streak: bool
    total_count: int
    activities: List[CalendarActivityDetail] = Field(default_factory=list)


class StreakCalendarResponse(BaseModel):
    year: int
    month: int
    active_days_count: int
    days: List[StreakCalendarDay] = Field(default_factory=list)


class StreakActivityRuleSchema(BaseModel):
    activity_type: str
    label: str
    unit: str
    description: str
    enabled: bool
    min_count: int = Field(..., ge=1, le=500)


class StreakActivityRuleUpdate(BaseModel):
    activity_type: str
    enabled: bool
    min_count: int = Field(..., ge=1, le=500)


class StreakAdminConfigResponse(BaseModel):
    activities: List[StreakActivityRuleSchema]
    reminder_enabled: bool
    reminder_hour_vn: int = Field(..., ge=0, le=23)


class StreakAdminConfigUpdate(BaseModel):
    activities: List[StreakActivityRuleUpdate]
    reminder_enabled: bool
    reminder_hour_vn: int = Field(..., ge=0, le=23)


class ClassDailyTrendItem(BaseModel):
    date: date
    active_students: int
    total_activities: int
    by_type: Dict[str, int] = Field(default_factory=dict)


class ClassActivityBreakdownItem(BaseModel):
    activity_type: str
    label: str
    total_count: int
    active_students: int


class ClassTierDistributionItem(BaseModel):
    tier_id: Optional[UUID] = None
    tier_name: str
    badge_color: str
    student_count: int


class ClassStudentStreakItem(BaseModel):
    student_id: UUID
    full_name: str
    email: str
    avatar_url: Optional[str] = None
    current_streak: int
    longest_streak: int
    last_active_date: Optional[date] = None
    today_completed: bool
    risk_status: str  # safe | warning | inactive
    current_tier: Optional[StreakTierResponse] = None
    period_active_days: int
    period_total_activities: int
    activity_counts: Dict[str, int] = Field(default_factory=dict)


class ClassStreakSummary(BaseModel):
    total_students: int
    active_today_count: int
    active_today_rate: float
    keeping_streak_count: int
    at_risk_count: int
    avg_streak: float
    max_streak: int


class ClassStreakAnalyticsResponse(BaseModel):
    class_id: UUID
    class_name: str
    days: int
    summary: ClassStreakSummary
    daily_trend: List[ClassDailyTrendItem] = Field(default_factory=list)
    activity_breakdown: List[ClassActivityBreakdownItem] = Field(default_factory=list)
    tier_distribution: List[ClassTierDistributionItem] = Field(default_factory=list)
    students: List[ClassStudentStreakItem] = Field(default_factory=list)


class ClassStreakRemindRequest(BaseModel):
    student_ids: Optional[List[UUID]] = None
    custom_message: Optional[str] = Field(None, max_length=500)


class StreakReminderTriggerResponse(BaseModel):
    notified_count: int
    checked_count: int


class CenterClassRankingItem(BaseModel):
    class_id: UUID
    class_name: str
    total_students: int
    active_today_count: int
    active_today_rate: float
    avg_streak: float


class CenterStreakOverviewResponse(BaseModel):
    total_learners: int
    keeping_streak_count: int
    active_today_count: int
    active_today_rate: float
    at_risk_count: int
    avg_streak: float
    max_streak: int
    tier_distribution: List[ClassTierDistributionItem] = Field(default_factory=list)
    activity_breakdown: List[ClassActivityBreakdownItem] = Field(default_factory=list)
    top_classes: List[CenterClassRankingItem] = Field(default_factory=list)
