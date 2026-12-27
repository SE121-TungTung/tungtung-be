from fastapi import APIRouter, Depends, Path, Query, BackgroundTasks, status
from datetime import date
from typing import Optional, Dict, Any, List
from sqlalchemy.orm import Session
from uuid import UUID

from app.core.database import get_db
from app.dependencies import (
    get_current_admin_user,
    get_current_active_user,
    get_current_week_range,
    require_any_role,
)
from app.models.user import UserRole
from app.services.schedule.schedule_service import schedule_service
from app.services.schedule.schedule_config_service import schedule_config_service
from app.schemas.schedule.schedule_config import (
    ScheduleConfigHistoryItem,
    ScheduleOperatingConfig,
    ScheduleOperatingConfigUpdate,
)
from app.schemas.schedule.schedule import (
    ScheduleGenerateRequest, 
    ScheduleProposal, 
    SessionCreate, 
    SessionUpdate, 
    MakeupSessionCreate,
    SessionResponse, 
    WeeklySchedule,
    CalendarScheduleResponse
)

# Step 1: Import core components
from app.core.route import ResponseWrapperRoute
from app.schemas.base_schema import ApiResponse
from app.core.exceptions import APIException

# Step 1: Khai báo Router với ResponseWrapperRoute
router = APIRouter(prefix="/schedule", tags=["Schedule Management"], route_class=ResponseWrapperRoute)

# ============================================================
# SCHEDULE OPERATING HOURS CONFIGURATION
# ============================================================

@router.get("/config", response_model=ApiResponse[ScheduleOperatingConfig])
def get_schedule_config(
    db: Session = Depends(get_db),
    current_user = Depends(get_current_active_user),
):
    """Lấy cấu hình khung giờ hoạt động, bước lưới và mẫu ca học của trung tâm."""
    return ApiResponse(data=schedule_config_service.get_config(db))


@router.put("/config", response_model=ApiResponse[ScheduleOperatingConfig])
def update_schedule_config(
    payload: ScheduleOperatingConfigUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_any_role(UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN)),
):
    """Cập nhật cấu hình khung giờ hoạt động, khoảng nghỉ và mẫu ca học của trung tâm."""
    updated = schedule_config_service.update_config(
        db, payload, actor_id=current_user.id
    )
    return ApiResponse(data=updated, message="Đã cập nhật cấu hình khung giờ học")


@router.get("/config/history", response_model=ApiResponse[List[ScheduleConfigHistoryItem]])
def get_schedule_config_history(
    limit: int = Query(20, ge=1, le=50),
    db: Session = Depends(get_db),
    current_user = Depends(require_any_role(UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN)),
):
    """Lấy lịch sử các phiên bản đã lưu của cấu hình khung giờ học."""
    history = schedule_config_service.get_history(db, limit=limit)
    return ApiResponse(data=history)


# ============================================================
# SCHEDULE GENERATION & APPLY
# ============================================================

@router.post("/generate", response_model=ApiResponse[ScheduleProposal])
async def generate_schedule_proposal(
    request: ScheduleGenerateRequest,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin_user)
):
    """
    UC MF.3: Auto-schedule. 
    Generate schedule proposal để admin review (Hard Constraints check).
    """
    result = schedule_service.generate_schedule(db, request)
    return ApiResponse(data=result)

@router.post("/apply", status_code=status.HTTP_201_CREATED, response_model=ApiResponse[Dict[str, Any]])
async def apply_schedule_proposal(
    proposal: ScheduleProposal,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin_user)
):
    """
    UC MF.5: Admin confirm và apply proposal. 
    Thực hiện lưu Session và Trigger Notifications.
    """
    result = schedule_service.apply_proposal(db, proposal)
    return ApiResponse(data=result)

# ============================================================
# MANUAL SESSION MANAGEMENT
# ============================================================

@router.post("/sessions", status_code=status.HTTP_201_CREATED, response_model=ApiResponse[SessionResponse])
async def create_session(
    data: SessionCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin_user)
):
    """UC MF.3.1: Tạo session thủ công với Conflict Check"""
    result = await schedule_service.create_session_manual(db, data, background_tasks)
    return ApiResponse(data=result)

@router.put("/sessions/{session_id}", response_model=ApiResponse[SessionResponse])
async def update_session(
    data: SessionUpdate,
    session_id: UUID = Path(..., description="ID của Session cần cập nhật"),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin_user)
):
    """UC MF.3.3: Update session với Conflict Check"""
    result = schedule_service.update_session(db, session_id, data)
    return ApiResponse(data=result)

@router.delete("/sessions/{session_id}", response_model=ApiResponse[Dict[str, Any]])
async def delete_session(
    session_id: UUID = Path(..., description="ID của Session cần hủy"),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin_user)
):
    """UC MF.3.4: Cancel/Soft Delete session"""
    result = await schedule_service.delete_session(db, session_id)
    return ApiResponse(data=result)


@router.post("/sessions/{session_id}/makeup", status_code=status.HTTP_201_CREATED, response_model=ApiResponse[Dict[str, Any]])
async def create_makeup_session(
    data: MakeupSessionCreate,
    session_id: UUID = Path(..., description="ID của Session gốc đã hủy/hoãn"),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_active_user),
):
    """Tạo buổi học bù cho buổi học đã CANCELLED/POSTPONED (kiểm tra trùng lịch & sức chứa phòng)."""
    from app.models.user import UserRole
    if current_user.role not in (UserRole.TEACHER, UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Bạn không có quyền xếp lịch học bù.")
    result = schedule_service.create_makeup_session(db, session_id, data, actor_id=current_user.id)
    return ApiResponse(data=result, message="Đã tạo buổi học bù thành công")

# ============================================================
# SCHEDULE VIEWING
# ============================================================

@router.get("/weekly", tags=["Schedule Viewing"], response_model=ApiResponse[WeeklySchedule])
async def get_weekly_schedule_view(
    start_date: Optional[date] = Query(None, description="Ngày bắt đầu của tuần (YYYY-MM-DD)"),
    end_date: Optional[date] = Query(None, description="Ngày kết thúc của tuần (YYYY-MM-DD)"),
    class_id: Optional[UUID] = Query(None, description="Lọc theo ID lớp học"),
    user_id: Optional[UUID] = Query(None, description="Lọc theo ID người dùng (Giáo viên)"),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_active_user)
):
    """
    Lấy thời khóa biểu chi tiết dạng tuần, có thể lọc theo lớp hoặc giáo viên.
    """
    if not (start_date and end_date):
        start_date, end_date = get_current_week_range()
        
    result = schedule_service.get_weekly_schedule(
        db, start_date, end_date, class_id=class_id, user_id=user_id
    )
    return ApiResponse(data=result)


@router.get("/calendar", tags=["Schedule Viewing"], response_model=ApiResponse[CalendarScheduleResponse])
async def get_calendar_schedule_view(
    start_date: date = Query(..., description="Ngày bắt đầu (YYYY-MM-DD)"),
    end_date: date = Query(..., description="Ngày kết thúc (YYYY-MM-DD)"),
    class_id: Optional[UUID] = Query(None, description="Lọc theo ID lớp học"),
    teacher_id: Optional[UUID] = Query(None, description="Lọc theo ID giáo viên"),
    room_id: Optional[UUID] = Query(None, description="Lọc theo ID phòng học"),
    status: Optional[str] = Query(None, description="Lọc theo trạng thái"),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_active_user)
):
    """
    Lấy danh sách các buổi học cho FullCalendar:
    Hiển thị theo chế độ Tuần / Tháng với bộ lọc linh hoạt theo Giáo viên hoặc Phòng học.
    """
    result = schedule_service.get_calendar_schedule(
        db,
        start_date=start_date,
        end_date=end_date,
        class_id=class_id,
        teacher_id=teacher_id,
        room_id=room_id,
        status=status,
    )
    return ApiResponse(data=result)
