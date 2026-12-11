"""API Router for System-Wide Learning Streak, Tiers, Class Analytics & Reminders."""
from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.route import ResponseWrapperRoute
from app.dependencies import (
    get_current_active_user,
    get_current_admin_user,
    get_current_teacher_ta_or_admin,
)
from app.schemas.base_schema import ApiResponse
from app.schemas.streak import (
    CenterStreakOverviewResponse,
    ClassStreakAnalyticsResponse,
    ClassStreakRemindRequest,
    StreakAdminConfigResponse,
    StreakAdminConfigUpdate,
    StreakCalendarResponse,
    StreakReminderTriggerResponse,
    StreakTierCreate,
    StreakTierResponse,
    StreakTierUpdate,
    SystemStreakSummaryResponse,
)
from app.services.streak import get_vn_today, streak_service

router = APIRouter(
    prefix="/streak",
    tags=["Learning Streak"],
    route_class=ResponseWrapperRoute,
)


# ── Student / Learner Endpoints ──────────────────────────────


@router.get("/me", response_model=ApiResponse[SystemStreakSummaryResponse])
def get_my_streak(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    data = streak_service.get_user_streak(db, current_user.id)
    return ApiResponse(
        success=True,
        data=SystemStreakSummaryResponse.model_validate(data),
        message="Lấy thông tin chuỗi học tập thành công",
    )


@router.get("/me/calendar", response_model=ApiResponse[StreakCalendarResponse])
def get_my_streak_calendar(
    year: int = Query(default=None, ge=2020, le=2100),
    month: int = Query(default=None, ge=1, le=12),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    today = get_vn_today()
    target_year = year or today.year
    target_month = month or today.month
    data = streak_service.get_monthly_calendar(
        db, current_user.id, target_year, target_month
    )
    return ApiResponse(
        success=True,
        data=StreakCalendarResponse.model_validate(data),
        message="Lấy lịch hoạt động học tập thành công",
    )


@router.get("/tiers", response_model=ApiResponse[List[StreakTierResponse]])
def get_active_tiers(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    tiers = streak_service.list_tiers(db, include_inactive=False)
    return ApiResponse(
        success=True,
        data=[StreakTierResponse.model_validate(t) for t in tiers],
        message="Lấy danh sách cấp độ chuỗi thành công",
    )


# ── Center Admin Endpoints ───────────────────────────────────


@router.get("/admin/config", response_model=ApiResponse[StreakAdminConfigResponse])
def get_streak_admin_config(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin_user),
):
    cfg = streak_service.get_config(db)
    return ApiResponse(
        success=True,
        data=StreakAdminConfigResponse.model_validate(cfg),
        message="Lấy cấu hình chuỗi học tập thành công",
    )


@router.put("/admin/config", response_model=ApiResponse[StreakAdminConfigResponse])
def update_streak_admin_config(
    payload: StreakAdminConfigUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin_user),
):
    cfg = streak_service.update_config(db, payload, current_user.id)
    return ApiResponse(
        success=True,
        data=StreakAdminConfigResponse.model_validate(cfg),
        message="Cập nhật cấu hình chuỗi học tập thành công",
    )


@router.get("/admin/tiers", response_model=ApiResponse[List[StreakTierResponse]])
def list_all_streak_tiers(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin_user),
):
    tiers = streak_service.list_tiers(db, include_inactive=True)
    return ApiResponse(
        success=True,
        data=[StreakTierResponse.model_validate(t) for t in tiers],
        message="Lấy danh sách cấp độ chuỗi thành công",
    )


@router.post(
    "/admin/tiers",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiResponse[StreakTierResponse],
)
def create_streak_tier(
    payload: StreakTierCreate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin_user),
):
    tier = streak_service.create_tier(db, payload, current_user.id)
    return ApiResponse(
        success=True,
        data=StreakTierResponse.model_validate(tier),
        message="Tạo cấp độ chuỗi thành công",
    )


@router.put("/admin/tiers/{tier_id}", response_model=ApiResponse[StreakTierResponse])
def update_streak_tier(
    tier_id: UUID,
    payload: StreakTierUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin_user),
):
    tier = streak_service.update_tier(db, tier_id, payload, current_user.id)
    return ApiResponse(
        success=True,
        data=StreakTierResponse.model_validate(tier),
        message="Cập nhật cấp độ chuỗi thành công",
    )


@router.delete("/admin/tiers/{tier_id}", response_model=ApiResponse[dict])
def delete_streak_tier(
    tier_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin_user),
):
    streak_service.delete_tier(db, tier_id, current_user.id)
    return ApiResponse(
        success=True,
        data={},
        message="Xóa cấp độ chuỗi thành công",
    )


@router.get("/admin/overview", response_model=ApiResponse[CenterStreakOverviewResponse])
def get_center_streak_overview(
    days: int = Query(30, ge=7, le=90),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin_user),
):
    overview = streak_service.get_center_streak_overview(db, days=days)
    return ApiResponse(
        success=True,
        data=CenterStreakOverviewResponse.model_validate(overview),
        message="Lấy thống kê chuỗi toàn trung tâm thành công",
    )


@router.post(
    "/admin/reminders/trigger",
    response_model=ApiResponse[StreakReminderTriggerResponse],
)
def trigger_daily_streak_reminders(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin_user),
):
    result = streak_service.send_daily_streak_reminders(db, force=True)
    return ApiResponse(
        success=True,
        data=StreakReminderTriggerResponse.model_validate(result),
        message=f"Đã gửi thông báo nhắc nhở tới {result['notified_count']} học viên",
    )


# ── Class Analytics & Teacher/Admin Reminder Endpoints ───────


@router.get(
    "/classes/{class_id}/analytics",
    response_model=ApiResponse[ClassStreakAnalyticsResponse],
)
def get_class_streak_analytics(
    class_id: UUID,
    days: int = Query(14, ge=7, le=90),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_teacher_ta_or_admin),
):
    analytics = streak_service.get_class_streak_analytics(
        db=db,
        class_id=class_id,
        days=days,
        current_user=current_user,
    )
    return ApiResponse(
        success=True,
        data=ClassStreakAnalyticsResponse.model_validate(analytics),
        message="Lấy thống kê chuỗi học tập lớp thành công",
    )


@router.post(
    "/classes/{class_id}/remind",
    response_model=ApiResponse[StreakReminderTriggerResponse],
)
def remind_class_students(
    class_id: UUID,
    payload: ClassStreakRemindRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_teacher_ta_or_admin),
):
    result = streak_service.remind_class_at_risk_students(
        db=db,
        class_id=class_id,
        sender_user=current_user,
        student_ids=payload.student_ids,
        custom_message=payload.custom_message,
    )
    return ApiResponse(
        success=True,
        data=StreakReminderTriggerResponse.model_validate(result),
        message=f"Đã gửi nhắc nhở tới {result['notified_count']} học viên",
    )
