from fastapi import APIRouter, Depends, BackgroundTasks, Query
from sqlalchemy.orm import Session
from typing import List, Any, Optional
from uuid import UUID

from app.core.database import get_db
from app.dependencies import get_current_user, get_current_active_user, CommonQueryParams
from app.schemas.system.notification import NotificationResponse, BroadcastNotificationCreate
from app.repositories.notification import notification_repo
from app.services.system.notification_service import notification_service
from app.models.user import User, UserRole

# Step 1: Import core components
from app.core.route import ResponseWrapperRoute
from app.schemas.base_schema import ApiResponse, PaginationResponse
from app.core.exceptions import APIException

# Step 1: Khai báo Router với ResponseWrapperRoute
router = APIRouter(prefix="/notifications", tags=["Notifications"], route_class=ResponseWrapperRoute)

# ============================================================
# LIST NOTIFICATIONS
# ============================================================
@router.get("", response_model=PaginationResponse[NotificationResponse])
def get_my_notifications(
    params: CommonQueryParams = Depends(),
    skip: Optional[int] = Query(None, ge=0, description="Offset bản ghi (tương thích ngược)"),
    unread_only: bool = Query(False, description="Chỉ lấy thông báo chưa đọc"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Lấy danh sách thông báo của user hiện tại"""
    effective_skip = skip if skip is not None else params.skip
    effective_page = (effective_skip // params.limit) + 1 if (skip is not None and params.limit) else params.page

    noti = notification_repo.get_by_user(
        db,
        user_id=current_user.id,
        skip=effective_skip,
        limit=params.limit,
        unread_only=unread_only,
    )
    count = notification_repo.count_by_user(
        db,
        user_id=current_user.id,
        unread_only=unread_only,
    )
    
    # Step 3: Xử lý Pagination
    return PaginationResponse(
        data=noti,
        total=count,
        page=effective_page,
        limit=params.limit
    )

# ============================================================
# UNREAD COUNT & ACTIONS
# ============================================================
@router.get("/unread-count", response_model=ApiResponse[dict])
def get_unread_count(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Đếm số thông báo chưa đọc"""
    count = notification_repo.count_unread(db, user_id=current_user.id)
    return ApiResponse(data={"unread_count": count})

@router.put("/read-all", response_model=ApiResponse[Any])
async def mark_all_notifications_read(
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    """Mark ALL notifications as read for the current user"""
    result = await notification_service.mark_all_as_read(db, current_user.id)
    return ApiResponse(data=result)

@router.put("/{notification_id}/read", response_model=ApiResponse[NotificationResponse])
def mark_notification_read(
    notification_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Đánh dấu một thông báo là đã đọc"""
    noti = notification_service.mark_as_read(db, notification_id, current_user.id)
    
    if not noti:
        # Step 4: Thay thế Exception
        raise APIException(status_code=404, code="NOT_FOUND", message="Notification not found")
        
    return ApiResponse(data=noti)

@router.post("/broadcast", response_model=ApiResponse[Any])
def broadcast_notification(
    payload: BroadcastNotificationCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """Gửi thông báo diện rộng tới toàn bộ hệ thống hoặc nhóm người dùng cụ thể."""
    from app.services.system.notification_service import run_broadcast_task

    # Only System Admin or Center Admin can broadcast
    if current_user.role not in (UserRole.SYSTEM_ADMIN, UserRole.CENTER_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Only admins can broadcast notifications")
        
    # Determine target users
    user_ids = []
    if payload.target_type == "all":
        # Get all users
        users = db.query(User.id).filter(User.deleted_at.is_(None)).all()
        user_ids = [u.id for u in users]
    elif payload.target_type == "role":
        if not payload.target_role:
            raise APIException(status_code=400, code="BAD_REQUEST", message="target_role is required when target_type is 'role'")
        normalized_role = payload.target_role.strip().lower()
        if normalized_role == "admin":
            target_role_enum = UserRole.SYSTEM_ADMIN
        else:
            try:
                target_role_enum = UserRole(normalized_role)
            except ValueError:
                raise APIException(status_code=400, code="BAD_REQUEST", message=f"Invalid target_role: {payload.target_role}")
        users = db.query(User.id).filter(User.role == target_role_enum, User.deleted_at.is_(None)).all()
        user_ids = [u.id for u in users]
    elif payload.target_type == "specific_users":
        if not payload.target_user_ids:
            raise APIException(status_code=400, code="BAD_REQUEST", message="target_user_ids is required when target_type is 'specific_users'")
        user_ids = payload.target_user_ids
    else:
        raise APIException(status_code=400, code="BAD_REQUEST", message="Invalid target_type")
        
    if not user_ids:
        return ApiResponse(data={"success": True, "message": "No target users found to broadcast"})
        
    # Queue task in background to avoid blocking response
    background_tasks.add_task(
        run_broadcast_task,
        user_ids=user_ids,
        title=payload.title,
        content=payload.content,
        priority=payload.priority.value,
        action_url=payload.action_url,
        channels=payload.channels
    )
    
    return ApiResponse(data={"success": True, "target_count": len(user_ids), "message": "Notification broadcast queued successfully"})
